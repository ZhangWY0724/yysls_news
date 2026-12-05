可选自定义字体目录（优先于系统字体加载）：

- 如果部署在 Windows 服务器：无需放任何文件，程序会自动读取系统自带的微软雅黑。
- 如果部署在 Linux 服务器且希望与 Windows 渲染效果完全一致：
  可将本机 C:\Windows\Fonts\msyh.ttc 与 msyhbd.ttc（或任意中文字体重命名为 regular.ttf / bold.ttf）复制到本目录后重启程序即可。
