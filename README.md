# Agently Mail 邮箱插件

基于 ElainaBot_v2 框架开发的腾讯 Agent 邮箱服务插件，支持邮件收发、授权管理，附带 Web 管理面板。

## 功能特性

- ✅ **邮箱授权** - OAuth 扫码授权，安全便捷
- ✅ **跨平台支持** - Windows 使用本地 exe，Linux 使用全局 CLI
- ✅ **发送邮件** - 支持多收件人、抄送、密送
- ✅ **邮件列表** - 收件箱/已发送/回收站/垃圾邮件
- ✅ **读取邮件** - 查看邮件完整内容
- ✅ **搜索邮件** - 关键词搜索历史邮件
- ✅ **Web 管理面板** - 图形化操作界面
- ✅ **聊天命令** - 通过对话直接操作邮件

## 安装方法

### 1. 放置插件

将 `agently_mail` 文件夹放到 ElainaBot 的 `plugins/` 目录下：

```
plugins/
└── agently_mail/
    ├── main.py
    ├── README.md
    └── tencent-channel-cli.exe  (Windows 系统需要)
```

### 2. 准备 CLI 工具

#### Windows 系统
将 `tencent-channel-cli.exe` 直接放在 `plugins/agently_mail/` 目录下即可。
插件会自动检测并使用本地 exe 文件。

#### Linux / macOS 系统
需要全局安装 agently-cli：

```bash
npm install -g @tencent-qqmail/agently-cli
```

> Linux 系统不会读取本地的 exe 文件，会自动使用全局 `agently-cli` 命令。

### 3. 加载插件

重启 ElainaBot 或在 Web 面板中启用插件即可。

## 使用方法

### 聊天命令

所有命令默认**仅主人可用**，可在配置中修改。

| 命令 | 说明 | 示例 |
|------|------|------|
| `邮箱帮助` | 显示帮助信息 | `邮箱帮助` |
| `邮箱授权` | 获取授权链接完成授权 | `邮箱授权` |
| `邮箱状态` | 查看当前授权状态 | `邮箱状态` |
| `邮件列表 [数量]` | 查看收件箱邮件 | `邮件列表 20` |
| `读邮件 <ID>` | 读取指定邮件详情 | `读邮件 msg_xxx` |
| `发邮件 收件人\|主题\|内容` | 发送新邮件 | `发邮件 test@x.com\|测试\|你好` |
| `搜邮件 <关键词>` | 搜索邮件 | `搜邮件 项目进度` |

#### 发邮件格式说明

```
发邮件 收件人|主题|正文内容
```

- 多个收件人用逗号分隔：`a@x.com,b@x.com`
- 分隔符使用竖线 `|`

### Web 管理面板

在 ElainaBot Web 后台侧边栏找到「Agently Mail」进入管理面板：

- **状态概览** - 查看授权状态和已绑定邮箱
- **发邮件** - 表单化发送邮件，支持抄送/密送
- **邮件列表** - 按文件夹浏览邮件
- **搜索** - 关键词搜索邮件
- **设置** - 调整超时时间、权限配置

## 配置说明

配置文件自动生成在 `plugins/agently_mail/data/config.yaml`

```yaml
cli_timeout: 60          # CLI 命令超时时间（秒）
auth_timeout: 300        # 授权等待超时（秒）
mail_list_limit: 20      # 邮件列表默认条数
owner_only: true         # 是否仅主人可使用邮件功能
```

## 目录结构

```
agently_mail/
├── main.py                    # 插件主入口
├── README.md                  # 说明文档
├── requirements.txt           # 依赖（无额外依赖）
├── tencent-channel-cli.exe    # Windows CLI（自行放置）
└── data/                      # 运行时数据（自动生成）
    └── config.yaml            # 配置文件
```

## 注意事项

1. **首次使用必须先授权**：发送「邮箱授权」获取链接，在浏览器完成扫码授权
2. Windows 系统的 `tencent-channel-cli.exe` 需要自行放置到插件目录
3. Linux 系统需要提前通过 npm 全局安装 agently-cli
4. 邮件操作默认仅主人可用，防止群成员滥用
5. 大段邮件内容在聊天中会被截断，建议使用 Web 面板查看完整内容

## 相关链接

- Agent Mail 官网: https://agent.qq.com
- CLI 文档: https://agent.qq.com/doc/cli-setup.md
- ElainaBot_v2: https://github.com/ElainaCore/ElainaBot_v2
