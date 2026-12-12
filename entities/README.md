# 业务字典

知识库、Ossie 和 MaxCompute 本地模式共用业务字典，将产品、渠道等名称映射为查询使用的字段和值。
三种模式各自维护指标、维度和计算口径。

- `apps.yaml` 由产品维表同步。
- `app_aliases.yaml` 是人工维护的 app 别名覆盖层；同步 `apps.yaml` 不会覆盖它，
  loader 会把覆盖层里、自动生成文件没有的 key 合并进来（例如 `KVIO -> jovia_android`）。
- `channels.yaml` 由配置的渠道维表同步。未配置渠道维表时保留现有文件，存广告渠道（Facebook / Google / TikTok）。
- `payment_channels.yaml` 是支付/退款事实表 `channel` 列的收单机构（apple pay /
  google pay / waffo / clink / onerway），与广告渠道分开；支付卡上的“渠道”按它解析。
- 事件日活/月活卡片的 app 白名单是快照；新上架 app 后运行
  `python scripts/sync_event_apps.py` 从生产埋点表刷新四张卡片的 values。

更新字典从仓库根目录运行 `python -m src.sync_schema --source odps --entities`。
服务会在请求时识别文件更新。文件暂时读不出来时，依赖该字典的查询会收到错误提示。
