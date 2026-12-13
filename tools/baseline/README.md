# 基线源码（vendored）

`smoke_deploy.py` H 组逐字比对的基线：elder-xiaomi 仓提交 `c6f00e8`
（部署模式地址推导特性之前的最后一个提交）的
`server/app/config.py` 与 `server/app/routers/device_api.py` 原样副本。

2026-12-13 仓库拆分后 ajp1-backend 是全新历史，`git show c6f00e8:...`
取不到，故 vendored 于此。**不要修改这两个文件**——它们是"改动前行为"
的证据，改了 H 组就失去意义。
