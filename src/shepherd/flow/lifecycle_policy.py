"""生命周期完成策略快照 — completion policy snapshot at issue creation.

真源：``docs/design/work-item-status-and-roles.md``

- §3.0「状态来自生命周期版本」：已创建的工作项固定在其 ``lifecycle_version_id``，
  编辑生命周期不改变在途工作项的可用动作。
- §8.1 ``issues`` 增量列：``completion_policy`` = **创建时解析出的有效完成策略**，
  取值只有 ``independent`` / ``human_confirm``；**不存** ``project_default``
  （那是解析的输入，不是快照值）。

三条口径（每条都有对应测试）:

1. **只在创建时解析一次** —— 写进 ``issues.completion_policy`` 之后不再重算；
   项目 ``operating_mode`` 后续怎么改都不动在途行（本卡只做快照，不切完成/归档行为）。
2. **合法值只有两个** —— ``independent``（协作模式：由独立完成确认人确认）/
   ``human_confirm``（个人模式：必须人类 Issue owner 确认）。历史行与未快照行留空串，
   读面如实返回，**不伪造策略**。
3. **解析不了就保守** —— 模式缺失 / 非法 / 还没绑定项目时一律 ``human_confirm``：
   宁可要求人类确认，也不让智能体给自己盖章完成。

``lifecycle_versions`` 表族尚未落地（设计 §8.6「未落地」），因此
``lifecycle_version_id`` 当前由调用方显式传入；没人传就是空串 = **未版本化**。
读面照实返回空串，不用「默认版本」冒充一个不存在的版本行。
"""

from __future__ import annotations

#: 协作模式解析出的完成策略：完成确认人必须独立于经办人
COMPLETION_POLICY_INDEPENDENT = "independent"
#: 个人模式解析出的完成策略：必须由人类 Issue owner 确认
COMPLETION_POLICY_HUMAN_CONFIRM = "human_confirm"

#: 快照列的合法取值（顺序即文档顺序）；空串 = 未快照的历史/未登记行，不在本表里
VALID_COMPLETION_POLICIES: tuple[str, ...] = (
    COMPLETION_POLICY_INDEPENDENT,
    COMPLETION_POLICY_HUMAN_CONFIRM,
)

#: 项目运行模式 ``team`` —— 唯一会解析成 ``independent`` 的输入（与
#: ``flow/projects.py::VALID_OPERATING_MODES`` 同一判据；这里只认这一个值，
#: 其余（含 ``solo`` / 空串 / 老库缺列 / 脏值）都走保守分支）。
OPERATING_MODE_TEAM = "team"


def resolve_completion_policy(operating_mode: str | None) -> str:
    """按项目运行模式解析**创建时**的完成策略快照。

    ``team`` ⇒ ``independent``；其它一切输入（``solo`` / 空 / 未知 / 脏值）⇒
    ``human_confirm``。**不返回空串** —— 新建的行一定带一个可执行的策略。
    """
    if str(operating_mode or "").strip() == OPERATING_MODE_TEAM:
        return COMPLETION_POLICY_INDEPENDENT
    return COMPLETION_POLICY_HUMAN_CONFIRM


def is_valid_completion_policy(value: str | None) -> bool:
    """是否是合法的**快照值**（空串不算 —— 那是「未快照」，不是一种策略）。"""
    return str(value or "").strip() in VALID_COMPLETION_POLICIES
