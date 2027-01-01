from django.urls import path

from . import views, rules, workload, team_release

app_name = "assignment"
urlpatterns = [
    path("settings/workload/team/<uuid:team_id>/release/", team_release.team_release, name="team-release"),
    path("settings/workload/release/", workload.release_tickets, name="release"),
    path("settings/workload/", workload.workload, name="workload"),
    path("settings/workload/<uuid:ticket_id>/assign/", workload.manage_ticket, name="workload-assign"),
    path("settings/assignment/", rules.dashboard, name="index"),
    path("settings/assignment/common/", rules.dashboard, {"kind": "common"}, name="common"),
    path("settings/assignment/team/<uuid:team>/", rules.dashboard, {"kind": "team"}, name="team"),
    path("settings/assignment/team/<uuid:team>/categories/", rules.team_categories, name="team-categories"),
    path("settings/assignment/category-routes/", views.category_routes, name="category-routes"),
    path("settings/assignment/<uuid:staff_uuid>/", rules.dashboard, {"kind": "person"}, name="policy"),
    path("tickets/<uuid:ticket_id>/category/", views.category, name="ticket-category"),
    path("api/tickets/<uuid:ticket_id>/category", views.category, {"as_json": True}),
    path("api/internal/ticket-assignments/category-result", views.category_result, name="category-result"),
]
