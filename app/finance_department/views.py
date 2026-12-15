from rest_framework import viewsets, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from django.utils import timezone
from django.utils.dateparse import parse_date

from app.supplier.models import SupplierInvoice
from app.account.models import UserAccount, RoleAssignment
from .serializers import FinanceSupplierInvoiceSerializer


class FinanceSupplierInvoiceViewSet(viewsets.ModelViewSet):
    serializer_class = FinanceSupplierInvoiceSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None
    http_method_names = ['get', 'patch', 'head', 'options']
    queryset = SupplierInvoice.objects.none()

    def get_queryset(self):
        user = self.request.user

        if user.role == UserAccount.Role.SUPER_ADMIN:
            return SupplierInvoice.objects.select_related(
                'company_supplier__supplier',
                'submitted_by',
                'paid_by',
                'call_off__line_item__quotation__project',
            ).filter(status__in=[SupplierInvoice.Status.APPROVED, SupplierInvoice.Status.PAID])

        company = user.company
        if not company:
            role_assignment = RoleAssignment.objects.filter(user=user, role=user.role).first()
            if role_assignment:
                company = role_assignment.company

        if company:
            return SupplierInvoice.objects.select_related(
                'company_supplier__supplier',
                'submitted_by',
                'paid_by',
                'call_off__line_item__quotation__project',
            ).filter(
                company=company,
                status__in=[SupplierInvoice.Status.APPROVED, SupplierInvoice.Status.PAID],
            )

        return SupplierInvoice.objects.none()

    def partial_update(self, request, *args, **kwargs):
        invoice = self.get_object()
        paid = request.data.get('paid')
        if paid is True and invoice.status != SupplierInvoice.Status.PAID:
            invoice.status = SupplierInvoice.Status.PAID
            invoice.paid_by = request.user
            invoice.release_date = parse_date(str(request.data.get('release_date'))) or timezone.now().date()
        elif paid is False and invoice.status == SupplierInvoice.Status.PAID:
            invoice.status = SupplierInvoice.Status.APPROVED
            invoice.paid_by = None
            invoice.release_date = None

        if 'finance_comments' in request.data:
            invoice.finance_comments = request.data.get('finance_comments') or ''
        if 'date_scheduled' in request.data:
            raw = request.data.get('date_scheduled')
            invoice.date_scheduled = parse_date(str(raw)) if raw else None
        if 'release_date' in request.data and paid is None:
            raw = request.data.get('release_date')
            invoice.release_date = parse_date(str(raw)) if raw else None

        invoice.save()
        return Response(self.get_serializer(invoice).data, status=status.HTTP_200_OK)
