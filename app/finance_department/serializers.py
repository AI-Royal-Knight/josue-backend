from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from django.db.models import Sum
from django.utils import timezone
import datetime

from app.supplier.models import SupplierInvoice
from app.procurement_department.models import Quotation


class FinanceSupplierInvoiceSerializer(serializers.ModelSerializer):
    quote_ref = serializers.CharField(source="invoice_number", read_only=True)
    date_of_quote = serializers.DateField(source="invoice_date", read_only=True)
    project_name = serializers.SerializerMethodField()
    user_name = serializers.SerializerMethodField()
    paid = serializers.SerializerMethodField()
    paid_by_name = serializers.SerializerMethodField()
    quote_total = serializers.SerializerMethodField()
    sort_code = serializers.SerializerMethodField()
    account_number = serializers.SerializerMethodField()
    supplier_name = serializers.SerializerMethodField()

    credit_limit = serializers.SerializerMethodField()
    eom_payment_terms = serializers.SerializerMethodField()
    month_credit_used = serializers.SerializerMethodField()
    available_credit = serializers.SerializerMethodField()
    previous_month = serializers.SerializerMethodField()
    invoice_due_this_month = serializers.SerializerMethodField()
    commercial_comments = serializers.CharField(source="supplier_comments", read_only=True)
    supplier_quote_pdf_url = serializers.SerializerMethodField()

    class Meta:
        model = SupplierInvoice
        fields = (
            "id", "quote_ref", "date_of_quote", "project_name", "user_name",
            "sort_code", "account_number", "quote_total", "paid", "paid_by_name",
            "date_scheduled", "release_date", "finance_comments", "procurement_comments",
            "commercial_comments", "supplier_name", "credit_limit", "eom_payment_terms",
            "month_credit_used", "available_credit", "previous_month", "invoice_due_this_month",
            "supplier_quote_pdf_url", "status", "vat_amount",
        )

    def _company_supplier(self, obj):
        return getattr(obj, "company_supplier", None)

    def _supplier_profile(self, obj):
        cs = self._company_supplier(obj)
        return getattr(cs, "supplier", None) if cs else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_project_name(self, obj):
        try:
            if obj.call_off and obj.call_off.line_item and obj.call_off.line_item.quotation and obj.call_off.line_item.quotation.project:
                return obj.call_off.line_item.quotation.project.project_name
        except Exception:
            pass
        if obj.po_reference:
            q = Quotation.objects.filter(
                quote_ref=obj.po_reference, project__company_id=obj.company_id
            ).select_related("project").first()
            if q and q.project:
                return q.project.project_name
        return "-"

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_user_name(self, obj):
        if obj.submitted_by:
            return obj.submitted_by.full_name or obj.submitted_by.email
        return None

    @extend_schema_field(serializers.BooleanField())
    def get_paid(self, obj):
        return obj.status == SupplierInvoice.Status.PAID

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_paid_by_name(self, obj):
        if obj.paid_by:
            return obj.paid_by.full_name or obj.paid_by.email
        return None

    @extend_schema_field(serializers.FloatField())
    def get_quote_total(self, obj):
        try:
            return float((obj.amount or 0) + (obj.vat_amount or 0))
        except Exception:
            return float(obj.amount or 0)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_sort_code(self, obj):
        sp = self._supplier_profile(obj)
        return sp.sort_code if sp else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_account_number(self, obj):
        sp = self._supplier_profile(obj)
        return sp.account_number if sp else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_supplier_name(self, obj):
        sp = self._supplier_profile(obj)
        return sp.company_name if sp else None

    @extend_schema_field(serializers.FloatField())
    def get_credit_limit(self, obj):
        cs = self._company_supplier(obj)
        return float(cs.credit_limit or 0) if cs else 0

    @extend_schema_field(serializers.IntegerField())
    def get_eom_payment_terms(self, obj):
        cs = self._company_supplier(obj)
        return cs.eom_payment_terms if cs else 30

    @extend_schema_field(serializers.FloatField())
    def get_month_credit_used(self, obj):
        cs = self._company_supplier(obj)
        if not cs:
            return 0
        qs = SupplierInvoice.objects.filter(
            company_supplier=cs,
            status__in=[SupplierInvoice.Status.APPROVED, SupplierInvoice.Status.PAID],
        )
        total = sum(float(i.amount or 0) + float(i.vat_amount or 0) for i in qs)
        return total

    @extend_schema_field(serializers.FloatField())
    def get_available_credit(self, obj):
        return self.get_credit_limit(obj) - self.get_month_credit_used(obj)

    @extend_schema_field(serializers.FloatField())
    def get_previous_month(self, obj):
        cs = self._company_supplier(obj)
        if not cs:
            return 0
        today = timezone.now().date()
        first_day_this_month = today.replace(day=1)
        last_day_prev_month = first_day_this_month - datetime.timedelta(days=1)
        first_day_prev_month = last_day_prev_month.replace(day=1)
        qs = SupplierInvoice.objects.filter(
            company_supplier=cs,
            invoice_date__gte=first_day_prev_month,
            invoice_date__lte=last_day_prev_month,
        )
        return sum(float(i.amount or 0) + float(i.vat_amount or 0) for i in qs)

    @extend_schema_field(serializers.FloatField())
    def get_invoice_due_this_month(self, obj):
        cs = self._company_supplier(obj)
        if not cs:
            return 0
        today = timezone.now().date()
        first_day = today.replace(day=1)
        if today.month == 12:
            last_day = today.replace(year=today.year + 1, month=1, day=1) - datetime.timedelta(days=1)
        else:
            last_day = today.replace(month=today.month + 1, day=1) - datetime.timedelta(days=1)
        qs = SupplierInvoice.objects.filter(
            company_supplier=cs,
            status__in=[SupplierInvoice.Status.APPROVED],
            invoice_date__gte=first_day,
            invoice_date__lte=last_day,
        )
        return sum(float(i.amount or 0) + float(i.vat_amount or 0) for i in qs)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_supplier_quote_pdf_url(self, obj):
        if obj.file:
            request = self.context.get("request")
            if request:
                return request.build_absolute_uri(obj.file.url)
            return obj.file.url
        return None
