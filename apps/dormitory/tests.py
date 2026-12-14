from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.exceptions import PermissionDenied
from django.db.models.deletion import ProtectedError
from django.test import RequestFactory, SimpleTestCase, override_settings

from apps.accounts.models import Account
from apps.core.forms import AccountPasswordResetForm, ApplicationForm, MaintenanceForm, ProfileForm
from apps.core.templatetags.dms import format_vnd, money

from . import models, services, views
from .services import BusinessError, add_months, contract_end, contract_periods


class ContractCalendarTests(SimpleTestCase):
    def test_end_of_month_is_clamped_before_subtracting_day(self):
        self.assertEqual(contract_end(date(2027, 1, 31), 1), date(2027, 2, 27))

    def test_leap_year_february(self):
        self.assertEqual(contract_end(date(2028, 1, 31), 1), date(2028, 2, 28))
        self.assertEqual(contract_end(date(2028, 2, 29), 12), date(2029, 2, 27))

    def test_year_rollover(self):
        self.assertEqual(add_months(date(2026, 12, 31), 1), date(2027, 1, 31))

    def test_partial_calendar_months_are_billed_in_full(self):
        contract = SimpleNamespace(start_date=date(2026, 10, 15), end_date=date(2026, 11, 14))
        self.assertEqual(list(contract_periods(contract)), [date(2026, 10, 1), date(2026, 11, 1)])

    def test_checkout_requires_all_thirteen_intersecting_months(self):
        contract = SimpleNamespace(start_date=date(2026, 10, 28), end_date=date(2027, 10, 27))
        self.assertEqual(len(list(contract_periods(contract))), 13)


@override_settings(ALLOWED_HOSTS=["testserver"], SECURE_SSL_REDIRECT=False)
class AccountPasswordManagementTests(SimpleTestCase):
    def test_form_validates_policy_and_exact_confirmation(self):
        valid = AccountPasswordResetForm(
            {"new_password": "Newpass1", "confirm_password": "Newpass1"}
        )
        self.assertTrue(valid.is_valid(), valid.errors)

        mismatch = AccountPasswordResetForm(
            {"new_password": "Newpass1 ", "confirm_password": "Newpass1"}
        )
        self.assertFalse(mismatch.is_valid())
        self.assertIn("confirm_password", mismatch.errors)

        weak = AccountPasswordResetForm(
            {"new_password": "weakpass", "confirm_password": "weakpass"}
        )
        self.assertFalse(weak.is_valid())
        self.assertIn("new_password", weak.errors)

    def test_service_resets_password_revokes_session_hash_and_logs_audit(self):
        admin = Account(id=1, email="qtv@example.test", role="ADMIN", status="ACTIVE")
        target = Account(
            id=2,
            email="svnew@example.test",
            password=make_password("Oldpass1"),
            role="STUDENT",
            status="ACTIVE",
            must_change_password=False,
        )
        target.save = Mock()
        old_hash = target.get_session_auth_hash()

        with (
            patch("apps.dormitory.services.transaction.atomic"),
            patch(
                "apps.dormitory.services.Account.objects.select_for_update",
                return_value=SimpleNamespace(get=lambda **kwargs: target),
            ),
            patch("apps.dormitory.services.record_audit") as record_audit,
        ):
            services.reset_account_password(admin, 2, "Newpass1")

        self.assertTrue(target.check_password("Newpass1"))
        self.assertTrue(target.must_change_password)
        self.assertNotEqual(old_hash, target.get_session_auth_hash())
        target.save.assert_called_once_with(
            update_fields=["password", "must_change_password", "updated_at"]
        )
        record_audit.assert_called_once_with(
            admin, "ACCOUNT_PASSWORD_RESET", target, {"mustChangePassword": True}
        )

    def test_service_blocks_non_admin_and_self_reset(self):
        manager = Account(id=3, email="bql@example.test", role="MANAGER", status="ACTIVE")
        with patch("apps.dormitory.services.transaction.atomic"), self.assertRaises(PermissionDenied):
            services.reset_account_password(manager, 2, "Newpass1")

        admin = Account(id=1, email="qtv@example.test", role="ADMIN", status="ACTIVE")
        with (
            patch("apps.dormitory.services.transaction.atomic"),
            patch(
                "apps.dormitory.services.Account.objects.select_for_update",
                return_value=SimpleNamespace(get=lambda **kwargs: admin),
            ),
            self.assertRaises(BusinessError),
        ):
            services.reset_account_password(admin, 1, "Newpass1")

    def test_accounts_list_exposes_icon_password_lock_and_delete_actions(self):
        admin = Account(id=1, email="qtv@example.test", role="ADMIN", status="ACTIVE")
        student = Account(id=2, email="svnew@example.test", role="STUDENT", status="ACTIVE")
        request = RequestFactory().get("/accounts/manage/")
        request.user = admin

        with (
            patch(
                "apps.dormitory.views.Account.objects.order_by",
                return_value=[admin, student],
            ),
            patch("apps.dormitory.views.render", return_value=SimpleNamespace(status_code=200)) as render_mock,
        ):
            views.accounts_list(request)

        rows = render_mock.call_args.args[2]["rows"]
        self.assertEqual(rows[0]["actions"][0]["url"], "/accounts/password/?next=/accounts/manage/")
        self.assertEqual(rows[0]["actions"][0]["icon"], "key")
        self.assertEqual(len(rows[0]["actions"]), 1)
        self.assertEqual(rows[1]["actions"][0]["url"], "/accounts/manage/2/password/")
        self.assertEqual(rows[1]["actions"][0]["icon"], "key")
        self.assertEqual(rows[1]["actions"][1]["label"], "Khóa")
        self.assertEqual(rows[1]["actions"][1]["icon"], "lock")
        self.assertEqual(rows[1]["actions"][2]["action"], "delete")
        self.assertEqual(rows[1]["actions"][2]["icon"], "trash")

        own_req = RequestFactory().get("/accounts/manage/1/password/")
        own_req.user = admin
        with patch("apps.dormitory.views.get_object_or_404", return_value=admin):
            own_resp = views.account_password_reset(own_req, 1)
        self.assertEqual(own_resp.status_code, 302)
        self.assertEqual(own_resp.url, "/accounts/password/?next=/accounts/manage/")

    def test_delete_account_protects_self_last_admin_and_related_records(self):
        admin = Account(id=1, email="qtv@example.test", role="ADMIN", status="ACTIVE")
        other_admin = Account(id=2, email="other@example.test", role="ADMIN", status="ACTIVE")
        target = Account(id=2, email="svnew@example.test", role="STUDENT", status="ACTIVE")

        with (
            patch("apps.dormitory.services.transaction.atomic"),
            patch(
                "apps.dormitory.services.Account.objects.select_for_update",
                return_value=SimpleNamespace(get=lambda **kwargs: admin),
            ),
            self.assertRaises(BusinessError),
        ):
            services.delete_account(admin, admin.pk)

        with (
            patch("apps.dormitory.services.transaction.atomic"),
            patch(
                "apps.dormitory.services.Account.objects.select_for_update",
                return_value=SimpleNamespace(get=lambda **kwargs: other_admin),
            ),
            patch(
                "apps.dormitory.services.Account.objects.filter",
                return_value=SimpleNamespace(count=lambda: 1),
            ),
            self.assertRaises(BusinessError),
        ):
            services.delete_account(admin, other_admin.pk)

        with (
            patch("apps.dormitory.services.transaction.atomic"),
            patch(
                "apps.dormitory.services.Account.objects.select_for_update",
                return_value=SimpleNamespace(get=lambda **kwargs: target),
            ),
            patch.object(target, "delete", side_effect=ProtectedError("protected", [target])),
            self.assertRaises(BusinessError),
        ):
            services.delete_account(admin, target.pk)


class BugManifestAndTesterRegressionTests(SimpleTestCase):
    def test_seed01_bug01_phone_requires_leading_zero(self):
        form = ProfileForm({"full_name": "Nguyễn Văn A", "phone": "1234567890", "emergency_phone": ""})
        self.assertFalse(form.is_valid())
        self.assertIn("phone", form.errors)

        valid_form = ProfileForm({"full_name": "Nguyễn Văn A", "phone": "0912345678", "emergency_phone": ""})
        self.assertTrue(valid_form.is_valid(), valid_form.errors)

        student = SimpleNamespace(pk=1, full_name="Old", phone="0901234567", emergency_phone=None, save=Mock())
        actor = Account(id=7, email="svocc@example.test", role="STUDENT", status="ACTIVE")
        with (
            patch("apps.dormitory.services.transaction.atomic"),
            patch("apps.dormitory.services._student", return_value=student),
        ):
            with self.assertRaises(BusinessError) as ctx:
                services.update_student_profile(actor, "Nguyễn Văn A", "1234567890", "")
            self.assertEqual(ctx.exception.status, 400)
            student.save.assert_not_called()

    def test_seed02_seed09_bug02_bug03_application_months_1_to_12_and_vietnamese_error(self):
        actor = Account(id=3, email="svnew@example.test", role="STUDENT", status="ACTIVE")
        with patch.object(ApplicationForm, "__init__", lambda self, *a, **kw: super(ApplicationForm, self).__init__(*a)):
            field = ApplicationForm.base_fields["months"]
            self.assertEqual(field.max_value, 12)
            self.assertNotIn("Invalid duration", " ".join(str(v) for v in field.error_messages.values()))

        today = services.business_now().date()
        student = SimpleNamespace(pk=1, gender="MALE")
        with (
            patch("apps.dormitory.services.transaction.atomic"),
            patch("apps.dormitory.services._student", return_value=student),
        ):
            for bad_months in (0, 13, 14):
                with self.subTest(months=bad_months), self.assertRaises(BusinessError) as ctx:
                    services.submit_application(actor, 1, today, bad_months)
                self.assertEqual(ctx.exception.status, 400)
                self.assertNotIn("Invalid duration", ctx.exception.message)
                self.assertIn("1 đến 12 tháng", ctx.exception.message)

    def test_seed03_approve_application_locks_room_with_select_for_update(self):
        manager = Account(id=2, email="bql@example.test", role="MANAGER", status="ACTIVE")
        today = services.business_now().date()
        student = SimpleNamespace(pk=1, account_id=3, gender="MALE")
        app = SimpleNamespace(
            pk=10, student_id=1, room_id=5, status="PENDING",
            start_date=today, end_date=today, rejection_reason=None,
            save=Mock(), get_status_display=lambda: "Đã duyệt",
        )
        room = SimpleNamespace(pk=5, status="ACTIVE", gender="MALE", capacity=1, monthly_price=1000000)
        select_room = Mock(return_value=SimpleNamespace(get=lambda **kw: room))
        with (
            patch("apps.dormitory.services.transaction.atomic"),
            patch("apps.dormitory.services.Application.objects.get", return_value=app),
            patch("apps.dormitory.services.Student.objects.select_for_update", return_value=SimpleNamespace(get=lambda **kw: student)),
            patch("apps.dormitory.services.Application.objects.select_for_update", return_value=SimpleNamespace(get=lambda **kw: app)),
            patch("apps.dormitory.services.Room.objects.select_for_update", select_room),
            patch("apps.dormitory.services.room_availability", return_value=1),
            patch("apps.dormitory.services.Contract.objects.filter", return_value=SimpleNamespace(exists=lambda: False)),
            patch("apps.dormitory.services.Contract.objects.create", return_value=SimpleNamespace(pk=99)),
            patch("apps.dormitory.services.record_audit"),
            patch("apps.dormitory.services._notify"),
        ):
            services.process_application(manager, 10, action="approve")
        select_room.assert_called_once()

    def test_seed04_bug04_pay_invoice_is_idempotent(self):
        actor = Account(id=7, email="svocc@example.test", role="STUDENT", status="ACTIVE")
        student = SimpleNamespace(pk=5, account_id=7)
        invoice = SimpleNamespace(pk=2, status="PAID", total_amount=1200000, contract_id=2, contract=SimpleNamespace(student_id=5))
        existing_payment = SimpleNamespace(pk=1, receipt_code="DEMO-202611-000001", amount=1200000)
        with (
            patch("apps.dormitory.services.transaction.atomic"),
            patch("apps.dormitory.services.Invoice.objects.select_related", return_value=SimpleNamespace(get=lambda **kw: invoice)),
            patch("apps.dormitory.services._owned", return_value=student),
            patch("apps.dormitory.services.Contract.objects.select_for_update", return_value=SimpleNamespace(get=lambda **kw: invoice.contract)),
            patch("apps.dormitory.services.Invoice.objects.select_for_update", return_value=SimpleNamespace(get=lambda **kw: invoice)),
            patch("apps.dormitory.services.Payment.objects.get", return_value=existing_payment) as get_payment,
            patch("apps.dormitory.services.Payment.objects.create") as create_payment,
            patch("apps.dormitory.services.record_audit") as audit,
            patch("apps.dormitory.services._notify") as notify,
        ):
            first = services.pay_invoice(actor, 2)
            second = services.pay_invoice(actor, 2)
        self.assertEqual(first.receipt_code, "DEMO-202611-000001")
        self.assertEqual(second.receipt_code, "DEMO-202611-000001")
        self.assertEqual(get_payment.call_count, 2)
        create_payment.assert_not_called()
        audit.assert_not_called()
        notify.assert_not_called()

    def test_seed05_bug05_transfer_effective_period_is_next_month(self):
        manager = Account(id=2, email="bql@example.test", role="MANAGER", status="ACTIVE")
        fixed_now = datetime(2026, 10, 15, 10, 0, 0)
        student = SimpleNamespace(pk=5, account_id=7, gender="MALE")
        contract = SimpleNamespace(
            pk=2, status="OCCUPIED", room_id=8, monthly_price=1200000,
            invoices=SimpleNamespace(filter=lambda **kw: SimpleNamespace(exists=lambda: False)),
            save=Mock(),
        )
        transfer = SimpleNamespace(
            pk=1, student_id=5, contract_id=2, source_room_id=8, target_room_id=7,
            status="PENDING", rejection_reason=None, save=Mock(),
            get_status_display=lambda: "Đã duyệt",
        )
        rooms = {
            8: SimpleNamespace(pk=8, status="ACTIVE", gender="MALE", capacity=3, monthly_price=1200000),
            7: SimpleNamespace(pk=7, status="ACTIVE", gender="MALE", capacity=3, monthly_price=1800000),
        }
        with (
            patch("apps.dormitory.services.transaction.atomic"),
            patch("apps.dormitory.services.business_now", return_value=fixed_now),
            patch("apps.dormitory.services.TransferRequest.objects.get", return_value=transfer),
            patch("apps.dormitory.services.Student.objects.select_for_update", return_value=SimpleNamespace(get=lambda **kw: student)),
            patch("apps.dormitory.services.Contract.objects.select_for_update", return_value=SimpleNamespace(get=lambda **kw: contract)),
            patch("apps.dormitory.services.TransferRequest.objects.select_for_update", return_value=SimpleNamespace(get=lambda **kw: transfer)),
            patch("apps.dormitory.services._rooms_locked", return_value=rooms),
            patch("apps.dormitory.services.room_availability", return_value=2),
            patch("apps.dormitory.services.price_for_period", return_value=1200000),
            patch("apps.dormitory.services.ContractRoomPriceHistory.objects.create") as create_history,
            patch("apps.dormitory.services.record_audit"),
            patch("apps.dormitory.services._notify"),
        ):
            services.process_transfer(manager, 1, action="approve")
        self.assertEqual(create_history.call_args.kwargs["effective_period"], date(2026, 11, 1))

    def test_bug06_bug07_seed18_maintenance_validations_and_no_reopen(self):
        form_zwsp = MaintenanceForm({
            "title": "\u200b\u200b\u200b\u200b\u200b",
            "description": "Mô tả hợp lệ dài hơn mười ký tự.",
            "priority": "NORMAL",
        })
        self.assertFalse(form_zwsp.is_valid())
        self.assertIn("title", form_zwsp.errors)

        actor = Account(id=7, email="svocc@example.test", role="STUDENT", status="ACTIVE")
        student = SimpleNamespace(pk=5, account_id=7)
        contract = SimpleNamespace(pk=2, room_id=8)
        with (
            patch("apps.dormitory.services.transaction.atomic"),
            patch("apps.dormitory.services._student", return_value=student),
            patch("apps.dormitory.services._occupied_locked", return_value=contract),
        ):
            with self.assertRaises(BusinessError) as short_desc:
                services.submit_maintenance(actor, "Hỏng đèn", "Ngắn", "NORMAL")
            self.assertEqual(short_desc.exception.status, 400)

            with self.assertRaises(BusinessError) as null_desc:
                services.submit_maintenance(actor, "Hỏng đèn", None, "NORMAL")
            self.assertEqual(null_desc.exception.status, 400)

            with self.assertRaises(BusinessError) as zwsp_title:
                services.submit_maintenance(actor, "\u200b" * 8, "Mô tả hợp lệ dài hơn mười ký tự.", "NORMAL")
            self.assertEqual(zwsp_title.exception.status, 400)

        manager = Account(id=2, email="bql@example.test", role="MANAGER", status="ACTIVE")
        completed_req = SimpleNamespace(pk=1, student_id=5, status="COMPLETED", resolution="Đã thay bóng đèn mới.", save=Mock())
        with (
            patch("apps.dormitory.services.transaction.atomic"),
            patch("apps.dormitory.services.MaintenanceRequest.objects.get", return_value=completed_req),
            patch("apps.dormitory.services.Student.objects.select_for_update", return_value=SimpleNamespace(get=lambda **kw: student)),
            patch("apps.dormitory.services.MaintenanceRequest.objects.select_for_update", return_value=SimpleNamespace(get=lambda **kw: completed_req)),
        ):
            with self.assertRaises(BusinessError) as reopen_err:
                services.process_maintenance(manager, 1, action="start")
            self.assertEqual(reopen_err.exception.status, 409)
            completed_req.save.assert_not_called()

    def test_seed10_seed11_bug17_currency_and_gender_labels(self):
        self.assertEqual(money(1200000), "1.200.000 VND")
        self.assertEqual(format_vnd(0), "0 VND")
        self.assertEqual(models.Gender.MALE.label, "Nam")
        self.assertEqual(models.Gender.FEMALE.label, "Nữ")
        rooms_tpl = (Path(settings.BASE_DIR) / "templates" / "dormitory" / "rooms.html").read_text(encoding="utf-8")
        self.assertIn("room.get_gender_display", rooms_tpl)
        self.assertNotIn("room.gender == 'MALE' %}Nữ", rooms_tpl)

    def test_bug16_seed13_csv_export_diacritics_formula_escaping_and_no_sleep(self):
        manager = Account(id=2, email="bql@example.test", role="MANAGER", status="ACTIVE")
        request = RequestFactory().get("/reports/invoices.csv")
        request.user = manager
        fake_invoice = SimpleNamespace(
            period=date(2026, 10, 1),
            room_amount=1200000,
            service_amount=80000,
            total_amount=1280000,
            get_status_display=lambda: "Chưa thanh toán",
            contract=SimpleNamespace(
                student=SimpleNamespace(student_code="SV000005", full_name="=CMD|' /C calc'!A0"),
                room=SimpleNamespace(code="A-109", building=SimpleNamespace(code="A")),
            ),
        )
        qs = SimpleNamespace(order_by=lambda *a: [fake_invoice])
        with patch("apps.dormitory.views.Invoice.objects.select_related", return_value=qs):
            response = views.report_csv(request)
        content = response.content.decode("utf-8-sig")
        lines = [line.strip() for line in content.strip().splitlines()]
        self.assertIn("Kỳ hóa đơn,Mã sinh viên,Họ tên,Tòa,Phòng,Tiền phòng,Phí dịch vụ,Tổng tiền,Trạng thái", lines[0])
        self.assertIn("'=CMD|' /C calc'!A0", lines[1])
        self.assertIn(",1200000,80000,1280000,", lines[1])

    def test_bug19_dashboard_counts_only_active_rooms(self):
        manager = Account(id=2, email="bql@example.test", role="MANAGER", status="ACTIVE")
        request = RequestFactory().get("/dashboard/")
        request.user = manager
        active_room = SimpleNamespace(
            code="A-101", status="ACTIVE", capacity=4, _used=1,
            get_gender_display=lambda: "Nam",
        )
        maint_room = SimpleNamespace(
            code="A-104", status="MAINTENANCE", capacity=5, _used=0,
            get_gender_display=lambda: "Nam",
        )

        class FakeRoomQS(list):
            def order_by(self, *args):
                return self

            def count(self):
                return len(self)

        fake_rooms = FakeRoomQS([active_room, maint_room])
        with (
            patch("apps.dormitory.views.Room.objects.select_related", return_value=SimpleNamespace(annotate=lambda **kw: fake_rooms)),
            patch("apps.dormitory.views.services.visible_notifications", return_value=[]),
            patch("apps.dormitory.views.Application.objects.filter", return_value=SimpleNamespace(count=lambda: 0)),
            patch("apps.dormitory.views.Invoice.objects.filter", return_value=SimpleNamespace(
                aggregate=lambda **kw: {"total": 1280000},
                values=lambda *a: SimpleNamespace(annotate=lambda **kw: []),
            )),
            patch("apps.dormitory.views.AuditLog.objects.select_related", return_value=[]),
            patch("apps.dormitory.views.render", return_value=SimpleNamespace(status_code=200)) as render_mock,
        ):
            views.dashboard(request)

        metrics = render_mock.call_args.args[2]["metrics"]
        available_metric = next(m for m in metrics if m["label"] == "Chỗ còn trống")
        unpaid_metric = next(m for m in metrics if m["label"] == "Công nợ chưa thu")
        self.assertEqual(available_metric["value"], 3)
        self.assertEqual(unpaid_metric["value"], "1.280.000 VND")

    def test_visual_and_js_crash_seeds_removed(self):
        css = (Path(settings.BASE_DIR) / "static" / "css" / "dms.css").read_text(encoding="utf-8")
        js = (Path(settings.BASE_DIR) / "static" / "js" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("#B0B0B0", css)
        self.assertNotIn("overflow-x: visible !important", css)
        self.assertNotIn("position: fixed; bottom: 0", css)
        self.assertNotIn("position:fixed;bottom:0", css)
        self.assertIn("overflow-x:auto", css)
        self.assertNotIn("missingInvoice", js)
        self.assertNotIn("occupancyRate.toFixed", js)
        self.assertIn("submitting", js)
