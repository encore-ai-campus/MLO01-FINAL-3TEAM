SUPER_ADMIN = "super_admin"
ENGINEER_ADMIN = "engineer_admin"
ENGINEER = "engineer"
VOC_ADMIN = "admin"
AGENT = "agent"
ENGINEERING_ROLES = (ENGINEER_ADMIN, ENGINEER)
VOC_STAFF_ROLES = (AGENT, "leader", "team_lead", "counselor")
VOC_ROLES = (VOC_ADMIN, *VOC_STAFF_ROLES)
ACCOUNT_ROLES = {
    SUPER_ADMIN: (ENGINEER_ADMIN, ENGINEER, VOC_ADMIN, AGENT),
    ENGINEER_ADMIN: (ENGINEER,),
    VOC_ADMIN: (AGENT,),
}
ROLE_NAMES = {
    SUPER_ADMIN: "슈퍼어드민", ENGINEER_ADMIN: "엔지니어 관리자", ENGINEER: "엔지니어",
    VOC_ADMIN: "상담사 관리자", AGENT: "상담사", "leader": "팀 리더",
    "team_lead": "팀 리더", "counselor": "상담사",
}


def is_voc_role(role):
    return role is None or role in VOC_ROLES


def can_engineer(role):
    return role in ENGINEERING_ROLES


def can_view_engineering(role):
    return role == SUPER_ADMIN or can_engineer(role)


def may_delete_account(actor_role, target_role):
    return actor_role in (SUPER_ADMIN, ENGINEER_ADMIN) and target_role in ACCOUNT_ROLES[actor_role]
