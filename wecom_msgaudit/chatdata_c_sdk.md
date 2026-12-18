# 会话记录拉取：必须使用官方 C SDK

根据[获取会话内容](https://developer.work.weixin.qq.com/document/path/91774)：

- 分页拉取会话：`GetChatData`
- 解密消息：`DecryptData`（需配置管理后台 RSA 公钥对应的**私钥**）
- 下载图片/视频等媒体：`GetMediaData`

以上接口在文档中均以 **Linux / Windows C SDK** 形式提供，**没有**「纯 HTTPS 拉取全部明文会话」的替代官方接口。

## 本仓库已提供的 Python 封装

- 模块：`wecom_msgaudit/finance_sdk.py`（`ctypes` 加载 `libWeWorkFinanceSdk_C.so`；与官方 `C_sdk/tool_testSdk.cpp` 一致：`GetChatData`/`DecryptData` 须 **`NewSlice` + `FreeSlice`**，`GetMediaData` 须 **`NewMediaData` + `FreeMediaData`**，勿在栈上构造 `Slice`/`MediaData` 后 `FreeSlice`，否则会 `free(): invalid pointer`）
- 命令：
  - `python main.py fetch-chat --seq 0 --limit 20`（需 `.env` 中 SDK 与 RSA 私钥）
  - `python main.py fetch-media --sdkfileid '...' -o /path/to/file`（`GetMediaData`）
- 同文档页的 **HTTPS** 辅助接口：`get_robot_info` → `python main.py robot-info --robot-id ...`（实现于 `wecom_msgaudit/http_client.py`）

可选环境变量 **`WECOM_SDK_PROXY`** / **`WECOM_SDK_PROXY_PASSWD`**：与官方 C 接口一致，供 `GetChatData`、`GetMediaData` 走 socks5/http 代理（见 `.env.example` 注释）。

## 服务器上解压 SDK（示例）

```bash
cd /data/vonjan/program/wechat_qiye
mkdir -p sdk_x86_v3 && tar -xf sdk_x86_v3_20250205.tar -C sdk_x86_v3
find sdk_x86_v3 -name 'libWeWorkFinanceSdk_C.so'
export WECOM_FINANCE_SDK_SO=/绝对路径/libWeWorkFinanceSdk_C.so
```

若运行时提示找不到 `.so`，请安装系统 `openssl` 相关依赖（v3 SDK 对应 OpenSSL 3.x），并保证 `LD_LIBRARY_PATH` 能加载 SDK 依赖（以官方包内说明为准）。

## RSA 私钥

`encrypt_random_key` 需用企业在管理后台配置的 **2048 位 RSA** 的**私钥**解密（PKCS#1），请与运维/管理员协作保管，勿提交到 Git。配置环境变量 `WECOM_RSA_PRIVATE_KEY_PATH`（及可选的 `_V2` / `_V3`）。
