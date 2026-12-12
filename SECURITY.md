# 安全策略

## 支持的版本

仅最新 Release 版本接受安全修复。

## 报告漏洞

请不要通过公开 Issue 报告安全漏洞。请使用 GitHub 的
[私密漏洞报告](https://github.com/jeblove/matinee/security/advisories/new)
功能提交，维护者会尽快确认并处理。

报告时请附：影响版本、复现步骤、影响范围。涉及用户邮箱、邀请码、
令牌等敏感数据的漏洞请优先报告。

## 部署方注意事项

- SMTP 授权码、Resend API Key、管理令牌只通过环境变量注入，不要写入
  配置文件或提交到仓库（`.gitignore` 已排除 `*.env`、`config.json`、
  `web.json`）。
- 网页订阅版请务必设置邀请码并置于 HTTPS 反向代理之后。
