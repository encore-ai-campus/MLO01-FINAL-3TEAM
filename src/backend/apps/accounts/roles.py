SUPER_ADMIN = "super_admin"
ENGINEER_ADMIN = "engineer_admin"
ENGINEER = "engineer"
VOC_ADMIN = "admin"
AGENT = "agent"
ENGINEERING_ROLES = (ENGINEER_ADMIN, ENGINEER, SUPER_ADMIN)
LEGACY_VOC_STAFF_ROLES = ("leader", "team_lead", "counselor")
VOC_STAFF_ROLES = (AGENT, *LEGACY_VOC_STAFF_ROLES)
VOC_ROLES = (VOC_ADMIN, *VOC_STAFF_ROLES)
ACCOUNT_ROLES = {
    SUPER_ADMIN: (ENGINEER_ADMIN, ENGINEER, VOC_ADMIN, AGENT),
    ENGINEER_ADMIN: (ENGINEER,),
    VOC_ADMIN: (AGENT,),
}
ROLE_NAMES = {
    SUPER_ADMIN: "슈퍼 어드민", ENGINEER_ADMIN: "엔지니어 관리자", ENGINEER: "일반 엔지니어",
    VOC_ADMIN: "VoC 관리자", AGENT: "일반 스태프", "leader": "팀 리더",
    "team_lead": "팀 리더", "counselor": "상담사",
}


def is_voc_role(role):
    return role is None or role in VOC_ROLES


def can_engineer(role):
    return role in ENGINEERING_ROLES



def may_change_account_role(actor_role, target_role):
    return actor_role == SUPER_ADMIN and (target_role or AGENT) in ACCOUNT_ROLES[SUPER_ADMIN]


def may_edit_account(actor_role, target_role):
    return (target_role or AGENT) in ACCOUNT_ROLES.get(actor_role, ()) or (
        actor_role == SUPER_ADMIN and target_role in LEGACY_VOC_STAFF_ROLES
    )


def may_delete_account(actor_role, target_role):
    return target_role in ACCOUNT_ROLES.get(actor_role, ())
