# GitHub About 文案（复制到仓库右上角 About）

`gh` CLI 未安装，About 与 Topics 需要在 GitHub 网页端设置，或安装 `gh` 后执行下面的命令。

## Description（一句话简介，GitHub About 输入框）

中文（<= 350 字符，可直接粘贴）：

```
可离线部署的边缘智能运维平台：真实 YOLO11n 视觉推理 → 事件生成 → 六类 Agent 协作研判 → 人工审批 → 报告，全程 Trace/Span 可追溯，不用 Mock 检测兜底。
```

English：

```
Offline-deployable edge operations platform: real YOLO11n vision inference → events → six-role agent triage → human approval → report, fully traceable with Trace/Span and no mocked detections.
```

## Topics（GitHub 仓库标签，用于检索曝光）

```
edge-computing
industrial-vision
ai-agents
multi-agent
workflow-orchestration
observability
tracing
llmops
fastapi
vue3
yolo
postgresql
celery
mqtt
offline-first
```

## 用 gh CLI 一次性设置（可选）

```bash
# 安装 gh 并登录后，在仓库根目录执行
gh repo edit qinglan-qaq/EdgePilot \
  --description "可离线部署的边缘智能运维平台：真实 YOLO11n 视觉推理 → 事件生成 → 六类 Agent 协作研判 → 人工审批 → 报告，全程 Trace/Span 可追溯，不用 Mock 检测兜底。" \
  --add-topic edge-computing,industrial-vision,ai-agents,multi-agent,workflow-orchestration \
  --add-topic observability,tracing,llmops,fastapi,vue3,yolo,postgresql,celery,mqtt,offline-first
```

## 提高曝光的其他位置

| 位置 | 建议 |
|---|---|
| 仓库 About | 用上面的 Description + Topics |
| README 首屏 | 已有中英文切换与项目简介；保持首段 3 行内说清「是什么 + 有何不同」 |
| 仓库 Website 字段 | 若有演示站点或文档站填这里 |
| Release | 首次发布打 tag（如 `v0.1.0`），Release 说明引用 README 的「核心能力」段 |
| 社交预览图 | 在 Settings → Social preview 上传一张 1280×640 截图 |
