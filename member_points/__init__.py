"""
周老师铁粉积分系统核心业务包 (member_points)。

模块划分：
- models.py      : 领域枚举与数据结构定义
- config.py      : 数据库、媒体留底目录与飞书多维表格配置加载
- matcher.py     : 连续相同汉字 (LCS) 模板匹配、关键词匹配、学生姓名与年级提取
- repository.py  : PostgreSQL 持久化仓储与内存仓储（供离线快速单测）
- engine.py      : 跨群唯一 ID 合并、去重状态机、人工复核审计留痕与家长积分汇总重算
- ingestor.py    : 企微会话存档消息增量消费、媒体永久留底、短时间窗分条消息合并、撤回回滚
- feishu_sync.py : 飞书多维表格自动建表（含双向关联）及 PG <-> 飞书双向增量同步
- cli.py         : 命令行编排入口
"""

from __future__ import annotations
