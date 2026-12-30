from django.urls import path

from . import customer_preview, views

app_name = "policy"
urlpatterns = [
    path("settings/policies/", views.entry, name="entry"),
    path("settings/policies/manage/", views.documents, name="documents"),
    path("settings/policies/routing/", views.routing_history, name="routing"),
    path("settings/policies/customer-preview/", customer_preview.preview, name="customer_preview"),
    path("settings/policies/imports/<uuid:job_id>/", views.pdf_import, name="pdf_import"),
    path("settings/policies/categories/", views.categories, name="categories"),
    path("settings/policies/documents/<uuid:document>/versions/", views.history, name="history"),
    path("settings/policies/documents/<uuid:document>/category/", views.document_category, name="document_category"),
    path("settings/policies/documents/<uuid:document>/revise/", views.documents, name="revise"),
    path("settings/policies/documents/<uuid:document>/delete/", views.delete_document, name="delete"),
    path("settings/policies/<uuid:version>/", views.preview, name="preview"),
    path("settings/policies/<uuid:version>/publish/", views.publish, name="publish"),
    path("api/v1/rag/counselor/answer", views.answer_question, name="counselor_answer"),
    path("api/v1/rag/counselor/retrieve", views.retrieve_question, name="counselor_retrieve"),
    path("api/policies/answer", views.answer_question, name="answer_question"),
    path("api/policies/traces/<uuid:execution>/original/<uuid:version>", views.trace_original, name="trace_original"),
    path("api/policies/search", views.search, name="search"),
    path("api/policies/sections/<uuid:section>/answer", views.ask, name="ask"),
]
