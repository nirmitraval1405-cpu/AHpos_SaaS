from django.urls import path
from . import views

urlpatterns = [
    path("", views.cash_dashboard, name="cash_dashboard"),
    path("open/", views.cash_shift_open, name="cash_shift_open"),
    path("history/", views.cash_history, name="cash_history"),
    path("audit/", views.cash_audit, name="cash_audit"),
    path("audit/export/csv/", views.cash_export_csv, name="cash_export_csv"),
    path("audit/export/pdf/", views.cash_export_pdf, name="cash_export_pdf"),
    path("closings/<int:pk>/review/", views.cash_review_closing, name="cash_review_closing"),
    path("movements/<int:pk>/reverse/", views.cash_reverse_movement, name="cash_reverse_movement"),
    path("<int:pk>/", views.cash_shift_detail, name="cash_shift_detail"),
    path("<int:pk>/movement/", views.cash_record_movement, name="cash_record_movement"),
    path("<int:pk>/adjust-opening/", views.cash_adjust_opening, name="cash_adjust_opening"),
    path("<int:pk>/close/", views.cash_shift_close, name="cash_shift_close"),
    path("<int:pk>/report/", views.cash_shift_report, name="cash_shift_report"),
    path("<int:pk>/reopen/", views.cash_reopen_shift, name="cash_reopen_shift"),
]
