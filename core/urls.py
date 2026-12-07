from django.urls import path, include
from django.contrib.auth import views as auth_views
from . import views
from . import stock_template  # STOCK_TEMPLATE_V1
from . import stock_approval_views as sav  # STOCK_APPROVALS_V1
from . import customer_views  # CUSTOMER_HISTORY_V1
from . import roles_views as rv  # ROLES_V1
from . import mc_renewals as mcr  # MC_RENEWALS_V1
from . import mc_commission_views as mcv  # MC_COMMISSION_V2
from . import mc_late as mcl  # MC_LATE_V1
from . import mc_admin as mca  # MC_ADMIN_V1
from . import mc_book_views as mbv  # MC_BOOK_V1

urlpatterns = [
    path('', views.landing_page, name='landing_page'),
    path('login/', views.custom_login, name='login'),
    path('logout/', views.user_logout, name='logout'),
    path('accounts/login/', views.custom_login, name='account_login'),

    # Password Reset (Django built-in)
    path('password-reset/', views.custom_password_reset, name='password_reset'),
    path('password-reset/done/', auth_views.PasswordResetDoneView.as_view(
        template_name='registration/password_reset_done.html',
    ), name='password_reset_done'),
    path('reset/<uidb64>/<token>/', views.CustomPasswordResetConfirmView.as_view(
        template_name='registration/password_reset_confirm.html',
    ), name='password_reset_confirm'),
    path('reset/done/', auth_views.PasswordResetCompleteView.as_view(
        template_name='registration/password_reset_complete.html',
    ), name='password_reset_complete'),

    # Dashboards
    path('staff/', views.staff_dashboard, name='staff_dashboard'),
    path('telecom/', views.staff_dashboard, name='telecom_dashboard'),
    path('manager/', views.manager_dashboard, name='manager_dashboard'),
    path('director/', views.director_dashboard, name='director_dashboard'),
    path('retail/', views.retail_dashboard, name='retail_dashboard'),
    path('multichoice/', views.multichoice_dashboard, name='multichoice_dashboard'),

    # Sales
    path('record-sale/', views.record_retail_sale, name='record_retail_sale'),
    path('record-multichoice/', views.record_multichoice_sale, name='record_multichoice_sale'),
    path('void-sale/<int:sale_id>/', views.void_sale, name='void_sale'),
    path('manager/sales-today/', views.manager_sales_today, name='manager_sales_today'),

    # MultiChoice
    path('multichoice/start-week/', views.start_weekly_report, name='start_weekly_report'),
    path('multichoice/close-week/', views.close_weekly_report, name='close_weekly_report'),
    path('record-balance/', views.record_balance, name='record_balance'),
    path('record-daily-balance/', views.record_daily_balance, name='record_daily_balance'),
    path('my-commissions/', views.my_commissions, name='my_commissions'),

    # Stock
    path('add-stock-safe/', views.add_stock_to_safe, name='add_stock_to_safe'),
    path('release-stock/', views.release_stock, name='release_stock'),

    # STOCK_APPROVALS_V1
    path('stock/approvals/', sav.stock_approvals, name='stock_approvals'),
    path('stock/approvals/<int:req_id>/approve/', sav.stock_approval_approve, name='stock_approval_approve'),
    path('stock/approvals/<int:req_id>/reject/', sav.stock_approval_reject, name='stock_approval_reject'),
    path('stock/approvals/<int:req_id>/cancel/', sav.stock_approval_cancel, name='stock_approval_cancel'),
    path('stock/approvals/<int:req_id>/edit/', sav.stock_approval_edit, name='stock_approval_edit'),
    path('stock/approvals/batch/<str:batch_ref>/', sav.stock_approval_batch, name='stock_approval_batch'),
    path('stock/audit/', sav.stock_audit, name='stock_audit'),
    path('approve-stock-request/<int:request_id>/', views.approve_stock_request, name='approve_stock_request'),
    path('request-stock/', views.request_stock, name='request_stock'),
    path('stock-log/', views.stock_movement_log, name='stock_movement_log'),
    path('stock-alerts/', views.stock_alerts, name='stock_alerts'),
    path('upload-retail-csv/', views.upload_retail_csv, name='upload_retail_csv'),
    path('upload-manager-csv/', views.upload_manager_csv, name='upload_manager_csv'),
    path('upload-director-csv/', views.upload_director_csv, name='upload_director_csv'),
    path('upload-stock-csv/', views.upload_stock_csv, name='upload_stock_csv'),
    path('stock-upload-template/', stock_template.stock_upload_template, name='stock_upload_template'),  # STOCK_TEMPLATE_V1

    # Director Safe
    path('director/safe/', views.director_safe_stock, name='director_safe_stock'),
    path('director/safe/add/', views.add_director_stock, name='add_director_stock'),
    path('director/safe/delete/<int:stock_id>/', views.delete_director_stock, name='delete_director_stock'),
    path('director/safe/release/', views.director_release_stock, name='director_release_stock'),
    path('director/safe/create-product/', views.create_director_product, name='create_director_product'),
    path('edit-director-stock/<int:stock_id>/', views.edit_director_stock, name='edit_director_stock'),

    # Director reports & tools
    path('daily-sales-report/', views.daily_sales_report, name='daily_sales_report'),
    path('director/all-stock/', views.director_all_branch_stock, name='director_all_branch_stock'),
    path('director/all-activities/', views.director_all_activities, name='director_all_activities'),
    path('director/payroll-summary/', views.payroll_deduction_summary, name='payroll_deduction_summary'),
    path('director/audit-log/', views.audit_log_view, name='audit_log_view'),
    path('branch-report-pdf/<int:branch_id>/', views.generate_branch_report_pdf, name='generate_branch_report_pdf'),
    path('export-report/', views.export_branch_report, name='export_branch_report'),
    path('attendance/export-pdf/', views.export_monthly_attendance_pdf, name='export_monthly_attendance_pdf'),

    # Retail
    path('staff-create-product/', views.staff_create_product, name='staff_create_product'),
    path('product-catalog/', views.product_catalog, name='product_catalog'),
    path('edit-staff-stock-price/<int:stock_id>/', views.edit_staff_stock_price, name='edit_staff_stock_price'),
    path('edit-staff-stock-quantity/<int:stock_id>/', views.edit_staff_stock_quantity, name='edit_staff_stock_quantity'),
    path('edit-product-price/<int:product_id>/', views.edit_product_price, name='edit_product_price'),

    # Telecom
    path('manager/create-target/', views.create_service_target, name='create_service_target'),
    path('staff-monthly-activity/', views.staff_monthly_activity, name='staff_monthly_activity'),
    path('approve/<int:activity_id>/', views.approve_activity, name='approve_activity'),
    path('record-physical-product/', views.record_physical_product, name='record_physical_product'),
    path('add-sim-received/', views.add_sim_received, name='add_sim_received'),
    path('set-sim-opening-balance/', views.set_sim_opening_balance, name='set_sim_opening_balance'),

    # Attendance
    path('attendance/', views.check_in, name='check_in'),
    path('check-out/', views.check_out, name='check_out'),
    path('attendance/history/', views.attendance_history, name='attendance_history'),
    path('director/attendance/', views.director_attendance_dashboard, name='director_attendance_dashboard'),
    path('director/manage-locations/', views.manage_branch_locations, name='manage_branch_locations'),

    # Staff movement
    path('staff-checkout/<int:staff_id>/', views.staff_checkout, name='staff_checkout'),
    path('staff-checkin/<int:staff_id>/', views.staff_checkin, name='staff_checkin'),

    # Expenses & misc
    path('record-expense/', views.record_expense, name='record_expense'),
    path('add-category/', views.add_category, name='add_category'),

    # CRM
    path('customer-crm/', views.customer_crm, name='customer_crm'),
    path('customer/<int:customer_id>/history/', customer_views.customer_history, name='customer_history'),  # CUSTOMER_HISTORY_V1
    path('my-customers/history/', customer_views.my_customer_history, name='my_customer_history'),

    # Commissions
    path('add-device-commission/', views.add_device_commission, name='add_device_commission'),
    path('commission-tracking/', views.commission_tracking, name='commission_tracking'),

    # Suppliers & Purchase Orders
    path('suppliers/', views.supplier_list, name='supplier_list'),
    path('suppliers/create/', views.supplier_create, name='supplier_create'),
    path('purchase-orders/', views.purchase_order_list, name='purchase_order_list'),
    path('purchase-orders/create/', views.purchase_order_create, name='purchase_order_create'),
    path('purchase-orders/<int:po_id>/receive/', views.purchase_order_receive, name='purchase_order_receive'),

    # Notifications
    path('notifications/', views.notifications_view, name='notifications_view'),
    path('notifications/count/', views.notification_count, name='notification_count'),
    path('multichoice/export-pdf/', views.multichoice_export_pdf, name='multichoice_export_pdf'),
    path('retail/sales-history/', views.retail_sales_history, name='retail_sales_history'),
    path('telecom/activity-history/', views.telecom_activity_history, name='telecom_activity_history'),
    path('invoice/<str:sale_type>/<int:sale_id>/', views.invoice_preview, name='invoice_preview'),
    path('invoice/<str:sale_type>/<int:sale_id>/pdf/', views.invoice_download_pdf, name='invoice_download_pdf'),
    path('invoice/<str:sale_type>/<int:sale_id>/receipt/', views.invoice_receipt, name='invoice_receipt'),
    path('wholesale/', views.wholesale_catalog, name='wholesale_catalog'),
    path('wholesale/add-device/', views.wholesale_add_device, name='wholesale_add_device'),
    path('wholesale/record-sale/', views.wholesale_record_sale, name='wholesale_record_sale'),
    path('director/multichoice-balance/', views.director_multichoice_balance, name='director_multichoice_balance'),

    # Moniepoint POS
    path('moniepoint/record/', views.record_moniepoint, name='record_moniepoint'),
    path('director/moniepoint-reconcile/', views.moniepoint_reconcile, name='moniepoint_reconcile'),

    # Loyalty
    path('loyalty/customer/<str:phone>/', views.loyalty_customer_lookup, name='loyalty_customer_lookup'),
    path('loyalty/redeem/', views.loyalty_redeem, name='loyalty_redeem'),

    # Change Log
    path('director/change-log/', views.change_log_view, name='change_log_view'),

    # Backup
    path('director/backups/', views.backup_history_view, name='backup_history_view'),
    path('director/backups/trigger/', views.trigger_backup, name='trigger_backup'),

    # Price Floor
    path('director/price-floors/', views.manage_price_floors, name='manage_price_floors'),

    # Barcode Scanning
    path('api/scan-barcode/', views.scan_barcode, name='scan_barcode'),

    # Cron Job Endpoints (for cron-job.org / external schedulers)
    path('cron/daily-digest/', views.cron_daily_digest, name='cron_daily_digest'),
    path('cron/backup/', views.cron_backup, name='cron_backup'),
    path('cron/mc-book-report/', mbv.mc_book_report_cron, name='mc_book_report_cron'),  # MC_BOOK_V1
    path('director/mc-book/', mbv.mc_book, name='mc_book'),  # MC_BOOK_V1
    path('director/mc-book/entry/', mbv.mc_book_entry, name='mc_book_entry'),  # MC_BOOK_V1
    path('director/mc-book/<int:pk>/decide/', mbv.mc_book_decide, name='mc_book_decide'),  # MC_BOOK_V1
    path('director/mc-book/<int:pk>/delete/', mbv.mc_book_entry_delete, name='mc_book_entry_delete'),  # MC_BOOK_V1
    path('director/mc-book/lock/', mbv.mc_period_lock, name='mc_period_lock'),  # MC_BOOK_V1
    path('director/mc-book/export/', mbv.mc_book_export, name='mc_book_export'),  # MC_BOOK_V1
    path('director/mc-book/email/', mbv.mc_book_email, name='mc_book_email'),  # MC_BOOK_V1
    path('multichoice/book/', mbv.mc_my_book, name='mc_my_book'),  # MC_BOOK_V1
    path('cron/sub-director-weekly/', views.cron_sub_director_weekly, name='cron_sub_director_weekly'),  # ROLES_V3
    path('cron/stock-alert/', views.cron_stock_alert, name='cron_stock_alert'),
    path('cron/monthly-reset/', views.cron_monthly_reset, name='cron_monthly_reset'),
    path('system/keepalive/', views.keepalive_ping, name='keepalive_ping'),
    path('offline/', views.offline_page, name='offline_page'),
    path('manifest.json', views.pwa_manifest, name='pwa_manifest'),
    path('catalog/', views.catalog_management, name='catalog_management'),
    path('catalog/slide/add/', views.catalog_add_slide, name='catalog_add_slide'),
    path('catalog/slide/<int:slide_id>/edit/', views.catalog_edit_slide, name='catalog_edit_slide'),
    path('catalog/slide/<int:slide_id>/delete/', views.catalog_delete_slide, name='catalog_delete_slide'),
    path('catalog/product/add/', views.catalog_add_product, name='catalog_add_product'),
    path('catalog/product/<int:product_id>/edit/', views.catalog_edit_product, name='catalog_edit_product'),
    path('catalog/product/<int:product_id>/delete/', views.catalog_delete_product, name='catalog_delete_product'),
    path('catalog/category/add/', views.catalog_add_category, name='catalog_add_category'),
    path('telecom/router-subscriptions/', views.router_subscriptions, name='router_subscriptions'),
    path('director/router-subscriptions/', views.router_subscriptions_overview, name='router_subscriptions_overview'),
    path('director/mc-retention/', views.mc_subscription_retention, name='mc_subscription_retention'),
    path('renewals-due/', mcr.mc_renewals, name='mc_renewals'),  # MC_RENEWALS_V1
    path('multichoice/balance-check/', mcv.mc_balance_check, name='mc_balance_check'),  # MC_COMMISSION_V2
    path('director/mc-commission/', mcv.mc_commission_review, name='mc_commission_review'),  # MC_COMMISSION_V2
    path('multichoice/missed/', mcl.mc_late_staff, name='mc_late_staff'),  # MC_LATE_V1
    path('director/mc-late/', mcl.mc_late_review, name='mc_late_review'),  # MC_LATE_V1
    path('director/mc-sales/', mca.mc_sales_admin, name='mc_sales_admin'),  # MC_ADMIN_V1
    path('director/mc-rebuild/<int:report_id>/', mca.mc_rebuild_week, name='mc_rebuild_week'),  # MC_ADMIN_V1
    path('director/mc-set-balance/<int:report_id>/', mca.mc_set_balance, name='mc_set_balance'),  # MC_SETBAL_V1
    path('multichoice/request-delete/<int:sale_id>/', mca.mc_void_request, name='mc_void_request'),  # MC_VOID_REQ_V1
    path('director/mc-void/<int:pk>/decide/', mca.mc_void_decide, name='mc_void_decide'),  # MC_VOID_REQ_V1
    path('director/mc-late/<int:pk>/decide/', mcl.mc_late_decide, name='mc_late_decide'),  # MC_LATE_V1
    path('director/mc-late/add/', mcl.mc_late_direct, name='mc_late_direct'),  # MC_LATE_V1
    path('director/mc-commission/<int:pk>/decide/', mcv.mc_commission_decide, name='mc_commission_decide'),  # MC_COMMISSION_V2
    path('cron/mc-renewal-nudge/', views.cron_mc_renewal_nudge, name='cron_mc_renewal_nudge'),  # MC_RENEWALS_V2
    path('manager/router-subscriptions/', views.router_subscriptions_overview, name='manager_router_subscriptions'),
    path('stock-transfer/', views.stock_transfer, name='stock_transfer'),
    path('director/stock-transfer-history/', views.stock_transfer_history, name='stock_transfer_history'),
    path('system/email-test/', views.email_diagnostic, name='email_diagnostic'),
    path('online-sales/log/', views.log_online_sale, name='log_online_sale'),
    path('multichoice/hardware-sale/', views.record_multichoice_hardware_sale, name='record_multichoice_hardware_sale'),
    path('multichoice/hardware-stock/add/', views.add_multichoice_hardware_stock, name='add_multichoice_hardware_stock'),
    path('online-sales/mine/', views.my_online_sales, name='my_online_sales'),
    path('online-sales/overview/', views.online_sales_overview, name='online_sales_overview'),
    path('manager/send-daily-report-whatsapp/', views.send_daily_report_whatsapp, name='send_daily_report_whatsapp'),
    path('manager/send-stock-request-whatsapp/', views.send_stock_request_whatsapp, name='send_stock_request_whatsapp'),
    path('manager/whatsapp-report/', views.whatsapp_report_page, name='whatsapp_report_page'),
    path('cron/whatsapp-report/', views.cron_whatsapp_report, name='cron_whatsapp_report'),
    path('director/monthly-performance/', views.monthly_performance, name='monthly_performance'),
    path('cron/archive-monthly-performance/', views.cron_archive_monthly_performance, name='cron_archive_monthly_performance'),
    path('cron/archive-staff-monthly-performance/', views.cron_archive_staff_monthly_performance, name='cron_archive_staff_monthly_performance'),
    path('my-customers/export/', views.export_my_customers_csv, name='export_my_customers_csv'),
    path('multichoice/add-weekly-funds/', views.add_weekly_funds, name='add_weekly_funds'),
    path('multichoice/void-sale/<int:sale_id>/', views.void_multichoice_sale, name='void_multichoice_sale'),
    path('cron/close-multichoice-week/', views.cron_close_multichoice_week, name='cron_close_multichoice_week'),
    path('cron/ensure-multichoice-open-week/', views.cron_ensure_multichoice_open_week, name='cron_ensure_multichoice_open_week'),
    path('director/momo-oversight/', views.momo_oversight, name='momo_oversight'),
    path('branch-duties/', rv.branch_duties, name='branch_duties'),  # ROLES_V1
    path('targets/', rv.set_branch_targets, name='set_branch_targets'),  # ROLES_V1
    path('director/sub-director-activity/', rv.sub_director_activity, name='sub_director_activity'),  # ROLES_V1
]
