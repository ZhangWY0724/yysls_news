from __future__ import annotations

import datetime
import subprocess
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

APP_DATA_DIR = Path.home() / ".yysls_token_helper"
CA_DIR = APP_DATA_DIR / "ca"
CA_CERT_PATH = CA_DIR / "ca_cert.pem"
CA_KEY_PATH = CA_DIR / "ca_key.pem"
CA_COMMON_NAME = "YYSLS Local Token Proxy CA"


def ensure_dirs() -> None:
    CA_DIR.mkdir(parents=True, exist_ok=True)


def ensure_ca_certificate() -> tuple[Path, Path]:
    """每台机器首次运行在本机随机生成唯一的本地根证书与私钥（绝不共用写死私钥）"""
    ensure_dirs()
    if CA_CERT_PATH.exists() and CA_KEY_PATH.exists():
        return CA_CERT_PATH, CA_KEY_PATH

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.datetime.now(datetime.timezone.utc)
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COUNTRY_NAME, "CN"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "YYSLS Local Debug Tool"),
            x509.NameAttribute(NameOID.COMMON_NAME, CA_COMMON_NAME),
        ]
    )

    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(private_key=key, algorithm=hashes.SHA256())
    )

    CA_KEY_PATH.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    CA_CERT_PATH.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return CA_CERT_PATH, CA_KEY_PATH


def ensure_host_certificate(hostname: str) -> tuple[Path, Path]:
    """为指定目标域名动态签发受本地 CA 信任的叶证书（含 SAN，满足现代 Chromium TLS 校验）"""
    ca_cert_path, ca_key_path = ensure_ca_certificate()
    safe_name = hostname.replace(":", "_").replace("*", "_")
    leaf_cert_path = CA_DIR / f"host_{safe_name}.crt.pem"
    leaf_key_path = CA_DIR / f"host_{safe_name}.key.pem"

    ca_cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())

    if leaf_cert_path.exists() and leaf_key_path.exists():
        try:
            existing = x509.load_pem_x509_certificate(leaf_cert_path.read_bytes())
            if existing.not_valid_after_utc > datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=7):
                existing.verify_directly_issued_by(ca_cert)
                return leaf_cert_path, leaf_key_path
        except Exception:
            pass

    ca_key = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)

    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.datetime.now(datetime.timezone.utc)
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, hostname),
        ]
    )

    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_cert.subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        # 现代 Chromium 要求叶证书有效期不超过 398 天
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(private_key=ca_key, algorithm=hashes.SHA256())
    )

    leaf_key_path.write_bytes(
        leaf_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    leaf_cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return leaf_cert_path, leaf_key_path


def _run_certutil(args: list[str]) -> tuple[int, str]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        ["certutil", *args],
        capture_output=True,
        text=True,
        encoding="gbk",
        errors="ignore",
        creationflags=creationflags,
    )
    output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    return proc.returncode, output


def _get_ca_sha1_thumbprint() -> str:
    if not CA_CERT_PATH.exists():
        return ""
    try:
        cert = x509.load_pem_x509_certificate(CA_CERT_PATH.read_bytes())
        return cert.fingerprint(hashes.SHA1()).hex().lower()
    except Exception:
        return ""


def is_ca_installed() -> bool:
    thumb = _get_ca_sha1_thumbprint()
    if not thumb:
        return False
    code, out = _run_certutil(["-verifystore", "-user", "Root", CA_COMMON_NAME])
    if code != 0 or CA_COMMON_NAME not in out:
        return False
    compact = "".join(out.split()).lower()
    return thumb in compact


def install_ca_to_user_store() -> tuple[bool, str]:
    ca_cert_path, _ = ensure_ca_certificate()
    code, out = _run_certutil(["-addstore", "-user", "Root", str(ca_cert_path)])
    if code == 0:
        return True, "根证书已安装到当前用户“受信任的根证书颁发机构”。"
    return False, f"安装根证书失败（如弹框点了“否”请重试）：{out}"


def uninstall_ca_from_user_store() -> tuple[bool, str]:
    code, out = _run_certutil(["-delstore", "-user", "Root", CA_COMMON_NAME])
    if code == 0:
        return True, "已从当前用户证书库卸载本工具根证书。"
    if "找不到" in out or "not found" in out.lower():
        return True, "当前用户证书库中未安装本工具根证书。"
    return False, f"卸载根证书失败：{out}"
