# GeoSpage 流量档案

这个仓库面向公众。会公布 **517 个域名及其日、周页面浏览量（PV）、访问次数、覆盖状态和汇总**。缺项不填零。任何有公开仓库访问权限的人都可以查看、下载和复用已发布历史。

仓库不存放 Cloudflare 账号标识、API 令牌、Web Analytics siteTag、IP、个人访客信息、请求原始日志或页面 URL。采集时仅在内存中使用 provider 分组标识来识别重复范围。不要把生产配置、令牌、用来核查的后台快照或工作站日志提交进仓库。

## 运行和出表

- GitHub Actions 默认分支每天 **02:17 UTC** 启动，亦可由有权限的维护者在默认分支手动运行。不监听 pull_request。先采集昨天完整 UTC 日，当次并补查前两天的未核实站（最多一共三天）。
- 每次重算最近一个已经结束的 UTC 周（周一至周日），所以补查一旦产生新实数会进入对应周表。周表保留全名单、逐站逐日缺口，七天都有实数的固定站组才可计算同组日均。部分覆盖小计和固定站组平均分别列出。
- data/daily/YYYY-MM-DD.json 或 .csv：逐站结果；data/weekly/START_to_END/summary.json、daily.csv、sites.csv、site_days.csv：周汇总、逐日、逐站和站日明细。12 月 11–17 日的历史首表按滚动七日，11 日留空；后续定时周表按 UTC 周一至周日。CI 不另存 Actions artifacts。
- Cloudflare 的浏览器采集未必覆盖所有真实页面加载；统计访问次数不等于独立用户或 IP。严格按 UTC，主域和 www 考察同一数据范围。只保留 sampleInterval 严格等于 1 的有效分组，排除 bot 标记为 1 的分组。已核实的全为爬虫流量可计 0；空响应、数据抽样、多个 siteTag 或接口失败不补零。脚本在回答采样时缩小范围，分段时只在整个时间窗都核实时计入。上游不保留超过七天的全量数据，正式采集默认三天内查漏。

## 给管理员

1. 自动任务需要仓库变量 ANALYTICS_ENABLED=true；启用前先校验凭证、不公开任何测试数据。在 GitHub Actions 的仓库 Secrets 设置 CLOUDFLARE_ACCOUNT_ID 及只对指定账户有 Analytics Read 的 CLOUDFLARE_API_TOKEN。Cloudflare Secrets 只注入采集步骤；不需要日志权限、Cloudflare Settings 写权限或全局账号密钥。令牌到期前需更换；不要在群聊或仓库发出令牌。
2. 确认 GitHub 允许 Actions 提交生成报表到默认分支；工作流使用默认 GITHUB_TOKEN，仅发布作业请求 contents: write。若分支规则不允许直接提交，须由管理员另行决定发版方式，不降低保护。第一次手动触发后核对三个已知站和覆盖结果，再依赖每日定时出数。
3. 管理员可本地先执行 python3 test_cli.py；只运行离线 fixture，不读 Cloudflare 账号和令牌。采集与周报需要 Python 3.9+、标准库，无依赖包。局部 API 故障仍会保留已核实数据和原确数，同时在 Actions 标记失败；未覆盖不等于 0。GitHub 的计划运行可能延迟，要看实际报告日期和 Actions 结果。

[Cloudflare Web Analytics 数据采样说明](https://developers.cloudflare.com/web-analytics/faq/#is-the-data-sampled) · [GraphQL Analytics API](https://developers.cloudflare.com/analytics/graphql-api/)
