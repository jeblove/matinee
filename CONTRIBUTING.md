# 贡献指南

感谢你对 Matinee 的兴趣。

## 开发环境

零第三方依赖，Python ≥ 3.10 即可：

```bash
git clone https://github.com/jeblove/matinee.git
cd matinee
python3 -m unittest discover -s tests   # 全部测试，不访问真实网络
```

## 提交规范

- 提交信息优先中文（专业术语除外），前缀用 Conventional Commits：
  `feat:` / `fix:` / `docs:` / `ci:` / `chore:` 等。
- 每次功能/修复完成并测试通过后再提交。
- 同步更新 `CHANGELOG.md`：顶部速览表保留最近 8 行，版本段落用
  `## [x.y.z] — 日期`，小节用 `### Feat/Fix/Docs（主题）— 副标题`，
  条目加粗领起。
- 版本号遵循 Semantic Versioning：新功能升次版本，修 bug 升修订号。

## 敏感信息

示例配置、测试夹具、文档中一律使用占位影院名/ID 与 `@example.com`
邮箱，不要提交真实影院 ID、个人邮箱、邀请码或任何密钥；
`.gitignore` 已排除 `config.json`、`web.json`、`*.env` 与 `data/`。

## 新增影院插件

参考 README「写一个新影院插件」一节与 `cinema_watcher/providers/`
下现有实现：实现 `fetch_showtimes()` 即可，核心的轮询、匹配、去重、
通知无需改动。请为新插件补单元测试（用录制的响应夹具，不打真实网络），
并在 PR 中说明接口来源与请求频率。
