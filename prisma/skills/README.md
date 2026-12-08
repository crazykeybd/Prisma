# AI 全流程 Skill

本目录保存 AI 助手“全流程”页签使用的 Skill 描述文件。每个 Skill 是一个独立 JSON 文件，文件名必须与文件内的 `id` 一致，例如 `nusolsys-lmr-workflow.json`。

可以在应用界面的“全流程”页签中点击“管理 Skill”，完成新增、修改、删除、导入和导出；也可以直接编辑或复制这里的 JSON 文件。修改会在刷新全流程状态后生效。

## 字段说明

```json
{
  "schema_version": 1,
  "id": "custom-workflow",
  "name": "自定义全流程测试",
  "version": "1.0.0",
  "description": "这个 Skill 的用途和边界。",
  "software_keys": ["nusolsyslmr"],
  "capabilities": ["plan", "apply", "run", "status", "diagnose", "rollback", "audit"],
  "enabled": true
}
```

- `id`：小写字母、数字、连字符或下划线，创建后建议不要修改。
- `software_keys`：适用软件的标识，可填写多个。
- `capabilities`：允许出现的流程阶段，只能从 `plan`、`apply`、`run`、`status`、`diagnose`、`rollback`、`audit` 中选择。
- `enabled`：设为 `false` 时，该 Skill 不参与新增计划。

Skill 只描述流程能力，不能包含脚本、命令、路径或可执行代码。AI 模型只能看到服务端校验后的名称、说明和哈希，不能读取本目录，也不能自行修改 Skill。应用中的写入、执行和回滚仍然需要人工审批。
