# Apple Music 歌单助手

Windows 桌面第一版。支持直接粘贴歌单，或导入 TXT、CSV、XLSX，并在 Apple Music 曲库中搜索候选歌曲。匹配结果需要你确认后才会批量加入云端歌单。

## 启动

要免安装 Python，解压发行包后双击 `AppleMusicPlaylistHelper.exe`。源码运行方式见下文。

需要已安装 Python 3.10 或更新版本。双击 `启动歌单助手.bat`。首次运行会检查并安装 Playwright。也可以在此文件夹打开 PowerShell，运行 `python -m pip install -r requirements.txt` 后再运行 `python app.py`。

## Apple Music 连接

点击“连接 Apple Music”，程序会打开独立的 Edge 或 Chrome 窗口。请在 Apple Music 网页中登录，等待桌面应用显示已连接，并让浏览器窗口保持打开。程序借用 Apple Music 网页内 MusicKit 会话里的令牌，在页面上下文中搜索曲库、读取歌单和添加曲目，因此不需要用户提供 `.p8` 私钥或手工生成开发者令牌。

网页登录配置保存在 `%LOCALAPPDATA%\AppleMusicPlaylistHelper\AppleMusicProfile`。该目录含有登录态，请勿分享或放进公开网盘。此方式依赖 Apple Music 网页内部 MusicKit 对象和 Web API，Apple 更新网页后可能需要更新程序。Apple Music API 和 MusicKit JS 资料可见 [Apple Music API 文档](https://developer.apple.com/documentation/applemusicapi) 与 [MusicKit JS 文档](https://developer.apple.com/documentation/musickitjs)。

添加曲库歌曲一般需要可用的 Apple Music 订阅。只存放在电脑本地、未加入 Apple Music 云端资料库的音频不在此版本范围内。

## 输入方式

- 一行一首的纯歌名
- `歌名 - 歌手` 或 `歌手 - 歌名`
- Excel 中带有歌名/曲名/Title、歌手/Artist、专辑/Album 标题的列
- 没有列标题的表格会把每行非空内容组合后尝试解析

搜索会尝试歌名、歌手、专辑的多种组合，并根据歌名和艺人相似度排序。直接英文曲名可以正常搜索。中文译名和曲库英文原名完全无共同文字时，结果取决于 Apple Music 自身的多语言索引以及艺人、专辑等辅助信息，应用会把候选列给你核对，不会保证仅凭完全不同的译名自动识别正确。

## 安全与当前限制

- Apple ID 登录直接在 Apple Music 网页完成，程序不读取密码或验证码。
- 专用浏览器配置目录会保存登录态，目录位置为 `%LOCALAPPDATA%\AppleMusicPlaylistHelper\AppleMusicProfile`，请按私密数据保管。
- Apple Music 网页内部的 MusicKit 对象和 API 属于网页实现细节，Apple 更新后可能需要维护。
- 当前只操作 Apple Music 云端歌单，不控制 Windows Apple Music 客户端界面。
- 歌单写入调用 Apple Music API。由于账户、地区和订阅状态不同，实际添加结果需要在自己的 Apple Music 账户中核实。
