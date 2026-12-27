from __future__ import annotations

import gzip
import json
import re
from pathlib import Path
from typing import Any

# ==============================================================================
# 轻量高速 Excel 公式图求值器（专为燕云十六声多流派 120 阶计算器设计）
# 支持全部 10 个公式函数: IF / AND / OR / MIN / MAX / SUM / SUMIF / IFERROR / VLOOKUP / XLOOKUP
# 特点: AST 预编译缓存 + VLOOKUP/XLOOKUP O(1) 行索引 + 惰性求值(安全跳过未触发的 #REF!)
# ==============================================================================

_TOKEN_RE = re.compile(
    r"""
    (?P<WS>\s+)
    | (?P<STRING>"[^"]*")
    | (?P<ERROR>\#[A-Z0-9/!]+!?)
    | (?P<NUMBER>\d+(?:\.\d+)?%?)
    | (?P<OP><=|>=|<>|[+\-*/^=<>(),:])
    | (?P<IDENT>(?:'[^']+'|[A-Za-z_\$\u4e00-\u9fff][A-Za-z0-9_\$\u4e00-\u9fff.]*)(?:!(?:\$?[A-Za-z]+\$?\d*|\$?[A-Za-z]+))?)
    """,
    re.VERBOSE,
)

_CELL_REF_RE = re.compile(r"^(?:(?P<sheet>[^!]+)!)?\$?(?P<col>[A-Za-z]+)\$?(?P<row>\d+)$")
_COL_ONLY_RE = re.compile(r"^(?:(?P<sheet>[^!]+)!)?\$?(?P<col>[A-Za-z]+)$")


def col_to_idx(col: str) -> int:
    n = 0
    for ch in col.upper():
        n = n * 26 + (ord(ch) - 64)
    return n


def idx_to_col(idx: int) -> str:
    if 1 <= idx < len(_IDX_TO_COL):
        return _IDX_TO_COL[idx]
    out: list[str] = []
    n = idx
    while n > 0:
        n, r = divmod(n - 1, 26)
        out.append(chr(65 + r))
    return "".join(reversed(out))


_IDX_TO_COL: list[str] = [""] + [
    (chr(64 + i) if i <= 26 else (chr(64 + (i - 1) // 26) + chr(65 + (i - 1) % 26)))
    for i in range(1, 201)
]


class _FormulaError(Exception):
    pass


def _tokenize(expr: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    n = len(expr)
    while pos < n:
        m = _TOKEN_RE.match(expr, pos)
        if not m:
            raise _FormulaError(f"无法解析公式字符: {expr[pos:pos+20]!r}")
        pos = m.end()
        kind = m.lastgroup
        if kind == "WS":
            continue
        assert kind is not None
        tokens.append((kind, m.group()))
    return tokens


class _Parser:
    """将 Excel 公式一次性编译为轻量元组 AST"""

    def __init__(self, tokens: list[tuple[str, str]], default_sheet: str) -> None:
        self.tokens = tokens
        self.pos = 0
        self.n = len(tokens)
        self.sheet = default_sheet

    def peek(self) -> tuple[str, str] | None:
        return self.tokens[self.pos] if self.pos < self.n else None

    def consume(self) -> tuple[str, str]:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def parse(self) -> Any:
        node = self.parse_cmp()
        return node

    def parse_cmp(self) -> Any:
        left = self.parse_add()
        while True:
            tok = self.peek()
            if tok and tok[0] == "OP" and tok[1] in ("=", "<>", "<", "<=", ">", ">="):
                op = self.consume()[1]
                right = self.parse_add()
                left = ("CMP", op, left, right)
            else:
                break
        return left

    def parse_add(self) -> Any:
        left = self.parse_mul()
        while True:
            tok = self.peek()
            if tok and tok[0] == "OP" and tok[1] in ("+", "-"):
                op = self.consume()[1]
                right = self.parse_mul()
                left = ("BIN", op, left, right)
            else:
                break
        return left

    def parse_mul(self) -> Any:
        left = self.parse_pow()
        while True:
            tok = self.peek()
            if tok and tok[0] == "OP" and tok[1] in ("*", "/"):
                op = self.consume()[1]
                right = self.parse_pow()
                left = ("BIN", op, left, right)
            else:
                break
        return left

    def parse_pow(self) -> Any:
        left = self.parse_unary()
        tok = self.peek()
        if tok and tok[0] == "OP" and tok[1] == "^":
            self.consume()
            right = self.parse_pow()
            return ("BIN", "^", left, right)
        return left

    def parse_unary(self) -> Any:
        tok = self.peek()
        if tok and tok[0] == "OP" and tok[1] in ("+", "-"):
            op = self.consume()[1]
            operand = self.parse_unary()
            return ("UNARY", op, operand)
        return self.parse_primary()

    def parse_primary(self) -> Any:
        tok = self.peek()
        if tok is None:
            return ("LIT", 0.0)
        kind, val = tok

        if kind == "NUMBER":
            self.consume()
            if val.endswith("%"):
                return ("LIT", float(val[:-1]) / 100.0)
            return ("LIT", float(val))

        if kind == "STRING":
            self.consume()
            return ("LIT", val[1:-1])

        if kind == "ERROR":
            self.consume()
            return ("ERR", val)

        if kind == "OP" and val == "(":
            self.consume()
            inner = self.parse_cmp()
            if self.peek() and self.peek() == ("OP", ")"):
                self.consume()
            return inner

        if kind == "IDENT":
            self.consume()
            # 函数调用
            if self.peek() == ("OP", "("):
                self.consume()
                args: list[Any] = []
                if self.peek() != ("OP", ")"):
                    while True:
                        args.append(self.parse_cmp())
                        if self.peek() == ("OP", ","):
                            self.consume()
                        else:
                            break
                if self.peek() == ("OP", ")"):
                    self.consume()
                fname = val.upper()
                if fname.startswith("_XLFN."):
                    fname = fname[6:]
                return ("CALL", fname, args)

            # 布尔字面量
            up = val.upper()
            if up == "TRUE":
                return ("LIT", True)
            if up == "FALSE":
                return ("LIT", False)

            # 区域引用 A1:B2 / A:A / 期望!L:L / 武学奇术!$A:$AAA
            if self.peek() == ("OP", ":"):
                self.consume()
                right_tok = self.consume()
                return self._make_range(val, right_tok[1])

            # 单单元格引用
            return self._make_cell_ref(val)

        self.consume()
        return ("LIT", 0.0)

    def _clean_sheet(self, s: str | None) -> str:
        if not s:
            return self.sheet
        if s.startswith("'") and s.endswith("'"):
            return s[1:-1]
        return s

    def _make_cell_ref(self, raw: str) -> Any:
        m = _CELL_REF_RE.match(raw)
        if m:
            sh = self._clean_sheet(m.group("sheet"))
            col = m.group("col").upper()
            row = int(m.group("row"))
            return ("CELL", sh, col, row)
        return ("LIT", raw)

    def _make_range(self, left: str, right: str) -> Any:
        m1 = _CELL_REF_RE.match(left)
        m2 = _CELL_REF_RE.match(right)
        if m1 and m2:
            sh = self._clean_sheet(m1.group("sheet"))
            c1, r1 = col_to_idx(m1.group("col")), int(m1.group("row"))
            c2, r2 = col_to_idx(m2.group("col")), int(m2.group("row"))
            return ("RANGE", sh, min(c1, c2), min(r1, r2), max(c1, c2), max(r1, r2))

        mc1 = _COL_ONLY_RE.match(left)
        mc2 = _COL_ONLY_RE.match(right)
        if mc1 and mc2:
            sh = self._clean_sheet(mc1.group("sheet"))
            c1, c2 = col_to_idx(mc1.group("col")), col_to_idx(mc2.group("col"))
            return ("COLRANGE", sh, min(c1, c2), max(c1, c2))

        raise _FormulaError(f"不支持的区域引用: {left}:{right}")


def _to_num(v: Any) -> float:
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if v is None or v == "":
        return 0.0
    try:
        return float(v)
    except Exception:
        return 0.0


def _to_bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return bool(v) and v.upper() != "FALSE"
    return False


class CompiledWorkbook:
    """预编译的流派计算器工作簿，单次完整求值耗时约 2~5 毫秒"""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.meta: dict[str, Any] = payload["meta"]
        self.sheets_val: dict[str, dict[tuple[str, int], Any]] = {}
        self.sheets_ast: dict[str, dict[tuple[str, int], Any]] = {}
        self.col_max_row: dict[tuple[str, str], int] = {}
        self.sheet_max_row: dict[str, int] = {}
        # 索引: sheet -> {col_idx: {key_str: first_row_num}} 用于 VLOOKUP / XLOOKUP O(1) 查表
        self.lookup_index: dict[tuple[str, int], dict[str, int]] = {}
        # 记录每张表非空单元格的 (col_idx, row_num) 集合，加速全列 SUM(L:L)
        self.col_rows: dict[tuple[str, int], list[int]] = {}

        for sh_name, sh_data in payload["sheets"].items():
            vmap: dict[tuple[str, int], Any] = {}
            amap: dict[tuple[str, int], Any] = {}
            max_r = 1
            col_rows_set: dict[int, set[int]] = {}

            for ref, val in (sh_data.get("values") or {}).items():
                m = _CELL_REF_RE.match(ref)
                if not m:
                    continue
                col, r = m.group("col").upper(), int(m.group("row"))
                vmap[(col, r)] = val
                ci = col_to_idx(col)
                col_rows_set.setdefault(ci, set()).add(r)
                if r > max_r:
                    max_r = r

            for ref, f_str in (sh_data.get("formulas") or {}).items():
                m = _CELL_REF_RE.match(ref)
                if not m:
                    continue
                col, r = m.group("col").upper(), int(m.group("row"))
                tokens = _tokenize(f_str)
                amap[(col, r)] = _Parser(tokens, sh_name).parse()
                ci = col_to_idx(col)
                col_rows_set.setdefault(ci, set()).add(r)
                if r > max_r:
                    max_r = r

            self.sheets_val[sh_name] = vmap
            self.sheets_ast[sh_name] = amap
            self.sheet_max_row[sh_name] = max_r
            for ci, rset in col_rows_set.items():
                self.col_rows[(sh_name, ci)] = sorted(rset)

            # 为 A 列构建精确查表索引（所有武学奇术/增益表均以 A 列为主键）
            idx_a: dict[str, int] = {}
            for r in sorted(col_rows_set.get(1, ())):
                v = vmap.get(("A", r))
                if v is not None and v != "":
                    ks = str(v).strip()
                    if ks not in idx_a:
                        idx_a[ks] = r
            self.lookup_index[(sh_name, 1)] = idx_a

    def create_session(self, overrides: dict[tuple[str, str, int], Any] | None = None) -> _EvalSession:
        return _EvalSession(self, overrides or {})


class _EvalSession:
    """单次面板求值会话（记忆化缓存，无状态污染，线程安全）"""

    def __init__(self, wb: CompiledWorkbook, overrides: dict[tuple[str, str, int], Any]) -> None:
        self.wb = wb
        self.cache: dict[tuple[str, str, int], Any] = dict(overrides)

    def get_cell(self, sheet: str, col: str, row: int) -> Any:
        key = (sheet, col, row)
        if key in self.cache:
            return self.cache[key]

        ast_map = self.wb.sheets_ast.get(sheet)
        if ast_map is not None and (col, row) in ast_map:
            val = self.eval_node(ast_map[(col, row)])
            self.cache[key] = val
            return val

        val_map = self.wb.sheets_val.get(sheet)
        if val_map is not None and (col, row) in val_map:
            val = val_map[(col, row)]
            self.cache[key] = val
            return val

        self.cache[key] = 0.0
        return 0.0

    def get_ref(self, ref: str, default_sheet: str = "期望") -> Any:
        m = _CELL_REF_RE.match(ref)
        if not m:
            raise _FormulaError(f"非法单元格引用: {ref}")
        sh = m.group("sheet") or default_sheet
        return self.get_cell(sh, m.group("col").upper(), int(m.group("row")))

    def eval_node(self, node: Any) -> Any:
        tag = node[0]

        if tag == "LIT":
            return node[1]

        if tag == "ERR":
            raise _FormulaError(node[1])

        if tag == "CELL":
            return self.get_cell(node[1], node[2], node[3])

        if tag == "UNARY":
            v = _to_num(self.eval_node(node[2]))
            return -v if node[1] == "-" else v

        if tag == "BIN":
            op = node[1]
            a = _to_num(self.eval_node(node[2]))
            b = _to_num(self.eval_node(node[3]))
            if op == "+":
                return a + b
            if op == "-":
                return a - b
            if op == "*":
                return a * b
            if op == "/":
                if b == 0.0:
                    raise _FormulaError("#DIV/0!")
                return a / b
            if op == "^":
                return a ** b
            raise _FormulaError(f"未知运算符 {op}")

        if tag == "CMP":
            op = node[1]
            a = self.eval_node(node[2])
            b = self.eval_node(node[3])
            # 字符串与数字混合时按 Excel 语义比较
            if isinstance(a, str) or isinstance(b, str):
                sa = "" if a is None else str(a)
                sb = "" if b is None else str(b)
                # 若两者都是纯数字字符串则数值比较，否则字符串不区分大小写
                if op in ("=", "<>"):
                    eq = sa.lower() == sb.lower()
                    return eq if op == "=" else (not eq)
                na, nb = _to_num(a), _to_num(b)
                if op == "<":
                    return na < nb
                if op == "<=":
                    return na <= nb
                if op == ">":
                    return na > nb
                if op == ">=":
                    return na >= nb
            else:
                na, nb = _to_num(a), _to_num(b)
                if op == "=":
                    return na == nb
                if op == "<>":
                    return na != nb
                if op == "<":
                    return na < nb
                if op == "<=":
                    return na <= nb
                if op == ">":
                    return na > nb
                if op == ">=":
                    return na >= nb

        if tag == "CALL":
            return self._eval_call(node[1], node[2])

        return 0.0

    def _iter_range_values(self, node: Any) -> list[Any]:
        tag = node[0]
        if tag == "RANGE":
            _, sh, c1, r1, c2, r2 = node
            out: list[Any] = []
            for r in range(r1, r2 + 1):
                for ci in range(c1, c2 + 1):
                    out.append(self.get_cell(sh, idx_to_col(ci), r))
            return out
        if tag == "COLRANGE":
            _, sh, c1, c2 = node
            out = []
            for ci in range(c1, c2 + 1):
                col_s = idx_to_col(ci)
                for r in self.wb.col_rows.get((sh, ci), ()):
                    out.append(self.get_cell(sh, col_s, r))
            return out
        val = self.eval_node(node)
        if isinstance(val, list):
            return val
        return [val]

    def _eval_call(self, fname: str, args: list[Any]) -> Any:
        if fname == "IF":
            cond = _to_bool(self.eval_node(args[0]))
            if cond:
                return self.eval_node(args[1]) if len(args) > 1 else True
            return self.eval_node(args[2]) if len(args) > 2 else False

        if fname == "IFERROR":
            try:
                return self.eval_node(args[0])
            except _FormulaError:
                return self.eval_node(args[1]) if len(args) > 1 else 0.0

        if fname == "AND":
            for a in args:
                if not _to_bool(self.eval_node(a)):
                    return False
            return True

        if fname == "OR":
            for a in args:
                if _to_bool(self.eval_node(a)):
                    return True
            return False

        if fname == "SUM":
            total = 0.0
            for a in args:
                if a[0] in ("RANGE", "COLRANGE"):
                    for v in self._iter_range_values(a):
                        if isinstance(v, (int, float)) and not isinstance(v, bool):
                            total += float(v)
                else:
                    v = self.eval_node(a)
                    if isinstance(v, list):
                        for x in v:
                            if isinstance(x, (int, float)) and not isinstance(x, bool):
                                total += float(x)
                    elif isinstance(v, (int, float)) and not isinstance(v, bool):
                        total += float(v)
            return total

        if fname == "SUMIF":
            # SUMIF(range, criteria, [sum_range])，支持通配符 * / ? 与常见比较符
            crit_range = args[0]
            crit_raw = self.eval_node(args[1])
            sum_range = args[2] if len(args) > 2 else crit_range

            def _match_criteria(val: Any) -> bool:
                if isinstance(crit_raw, str):
                    cs = crit_raw
                    for op in (">=", "<=", "<>", ">", "<", "="):
                        if cs.startswith(op):
                            rhs = cs[len(op):]
                            try:
                                lhs_n, rhs_n = _to_num(val), float(rhs)
                                if op == ">=":
                                    return lhs_n >= rhs_n
                                if op == "<=":
                                    return lhs_n <= rhs_n
                                if op == "<>":
                                    return lhs_n != rhs_n
                                if op == ">":
                                    return lhs_n > rhs_n
                                if op == "<":
                                    return lhs_n < rhs_n
                                return lhs_n == rhs_n
                            except Exception:
                                ls = str(val or "")
                                return (ls != rhs) if op == "<>" else (ls == rhs)
                    if "*" in cs or "?" in cs:
                        pat = "^" + re.escape(cs).replace(r"\*", ".*").replace(r"\?", ".") + "$"
                        return re.match(pat, str(val or ""), flags=re.IGNORECASE | re.DOTALL) is not None
                    return str(val or "").strip().lower() == cs.strip().lower()
                return _to_num(val) == _to_num(crit_raw)

            total = 0.0
            if crit_range[0] == "COLRANGE" and sum_range[0] == "COLRANGE":
                _, c_sh, c_c1, _ = crit_range
                _, s_sh, s_c1, _ = sum_range
                c_col = idx_to_col(c_c1)
                s_col = idx_to_col(s_c1)
                for r in self.wb.col_rows.get((c_sh, c_c1), ()):
                    cv = self.get_cell(c_sh, c_col, r)
                    if _match_criteria(cv):
                        sv = self.get_cell(s_sh, s_col, r)
                        if isinstance(sv, (int, float)) and not isinstance(sv, bool):
                            total += float(sv)
                return total

            c_vals = self._iter_range_values(crit_range)
            s_vals = self._iter_range_values(sum_range)
            for cv, sv in zip(c_vals, s_vals):
                if _match_criteria(cv) and isinstance(sv, (int, float)) and not isinstance(sv, bool):
                    total += float(sv)
            return total

        if fname == "MIN":
            vals: list[float] = []
            for a in args:
                for v in self._iter_range_values(a):
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        vals.append(float(v))
                    elif isinstance(v, str) and v != "":
                        try:
                            vals.append(float(v))
                        except Exception:
                            pass
            return min(vals) if vals else 0.0

        if fname == "MAX":
            vals = []
            for a in args:
                for v in self._iter_range_values(a):
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        vals.append(float(v))
                    elif isinstance(v, str) and v != "":
                        try:
                            vals.append(float(v))
                        except Exception:
                            pass
            return max(vals) if vals else 0.0

        if fname == "VLOOKUP":
            # VLOOKUP(lookup_value, table_array, col_index_num, [range_lookup])
            key_val = self.eval_node(args[0])
            table = args[1]
            col_offset = int(round(_to_num(self.eval_node(args[2]))))
            if key_val is None or key_val == "" or key_val == 0.0:
                raise _FormulaError("#N/A")
            ks = str(key_val).strip()

            if table[0] == "COLRANGE":
                _, sh, c1, _c2 = table
                target_ci = c1 + col_offset - 1
                idx_map = self.wb.lookup_index.get((sh, c1))
                if idx_map is not None:
                    r_found = idx_map.get(ks)
                    if r_found is None:
                        raise _FormulaError("#N/A")
                    return self.get_cell(sh, idx_to_col(target_ci), r_found)
                # 回退扫描
                c1_s = idx_to_col(c1)
                for r in self.wb.col_rows.get((sh, c1), ()):
                    if str(self.get_cell(sh, c1_s, r)).strip() == ks:
                        return self.get_cell(sh, idx_to_col(target_ci), r)
                raise _FormulaError("#N/A")

            if table[0] == "RANGE":
                _, sh, c1, r1, _c2, r2 = table
                c1_s = idx_to_col(c1)
                target_col_s = idx_to_col(c1 + col_offset - 1)
                for r in range(r1, r2 + 1):
                    if str(self.get_cell(sh, c1_s, r)).strip() == ks:
                        return self.get_cell(sh, target_col_s, r)
                raise _FormulaError("#N/A")

            raise _FormulaError("#VALUE!")

        if fname == "XLOOKUP":
            # XLOOKUP(lookup_value_or_range, lookup_array, return_array, [if_not_found])
            lookup_arg = args[0]
            lookup_arr = args[1]
            return_arr = args[2]
            not_found_node = args[3] if len(args) > 3 else None

            if lookup_arr[0] != "COLRANGE" or return_arr[0] != "COLRANGE":
                raise _FormulaError("#VALUE!")
            _, l_sh, l_c1, _ = lookup_arr
            _, r_sh, r_c1, _ = return_arr
            r_col_s = idx_to_col(r_c1)
            idx_map = self.wb.lookup_index.get((l_sh, l_c1), {})
            nf_val = self.eval_node(not_found_node) if (not_found_node is not None and not_found_node[0] == "LIT") else None

            def lookup_one(kv: Any) -> Any:
                if kv is None or kv == "" or kv == 0.0:
                    if nf_val is not None:
                        return nf_val
                    if not_found_node is not None:
                        return self.eval_node(not_found_node)
                    raise _FormulaError("#N/A")
                r_found = idx_map.get(kv if isinstance(kv, str) else str(kv))
                if r_found is None:
                    r_found = idx_map.get(str(kv).strip())
                if r_found is None:
                    if nf_val is not None:
                        return nf_val
                    if not_found_node is not None:
                        return self.eval_node(not_found_node)
                    raise _FormulaError("#N/A")
                return self.get_cell(r_sh, r_col_s, r_found)

            if lookup_arg[0] == "RANGE":
                _, sh, c1, r1, c2, r2 = lookup_arg
                sh_vals = self.wb.sheets_val.get(sh) or {}
                sh_asts = self.wb.sheets_ast.get(sh) or {}
                cache = self.cache
                out_list: list[Any] = []
                for r in range(r1, r2 + 1):
                    for ci in range(c1, c2 + 1):
                        cs = _IDX_TO_COL[ci]
                        ck = (sh, cs, r)
                        if ck in cache:
                            kv = cache[ck]
                        elif (cs, r) in sh_asts:
                            kv = self.get_cell(sh, cs, r)
                        else:
                            kv = sh_vals.get((cs, r), 0.0)
                        if kv is None or kv == "" or kv == 0.0 or kv == "N/a":
                            if nf_val is not None:
                                out_list.append(nf_val)
                                continue
                        out_list.append(lookup_one(kv))
                return out_list
            if lookup_arg[0] == "COLRANGE":
                return [lookup_one(kv) for kv in self._iter_range_values(lookup_arg)]
            return lookup_one(self.eval_node(lookup_arg))

        raise _FormulaError(f"不支持的函数: {fname}")


_COMPILED_CACHE: dict[str, CompiledWorkbook] = {}


def load_compiled_workbook(model_path: Path) -> CompiledWorkbook:
    key = str(model_path.resolve())
    if key not in _COMPILED_CACHE:
        if model_path.suffix == ".gz":
            with gzip.open(model_path, "rt", encoding="utf-8") as fp:
                payload = json.load(fp)
        else:
            payload = json.loads(model_path.read_text(encoding="utf-8"))
        _COMPILED_CACHE[key] = CompiledWorkbook(payload)
    return _COMPILED_CACHE[key]
