from drf_spectacular.utils import extend_schema
import os
from rest_framework.views import APIView
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status, viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.decorators import action
from django.utils import timezone
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.conf import settings
from core.utils import get_frontend_url, get_default_from_email

import secrets
from app.account.models import CompanySupplier, SupplierProfile, UserAccount, Invitation, RoleAssignment
from app.supplier.models import SupplierInvitation, SupplierInvoice
from app.project_admin.models import Project
from app.procurement_department.models import Quotation
from .serializers import (
    CompanySupplierSerializer, InviteSupplierSerializer,
    QuotationSerializer, ProjectNestedSerializer,
    ProcurementSupplierInvoiceSerializer
)

class SupplierListView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: dict})
    def get(self, request):
        # Determine the company for the current user
        company = None
        
        if request.user.role == UserAccount.Role.ADMIN:
            company = request.user.company
        elif request.user.role == UserAccount.Role.SUPER_ADMIN:
            # Super admin can see all
            suppliers = CompanySupplier.objects.select_related('supplier', 'supplier__user').all().order_by('-created_at')
            serializer = CompanySupplierSerializer(suppliers, many=True, context={'request': request})
            return Response(serializer.data, status=status.HTTP_200_OK)
        else:
            # For Procurement dept, get company from role assignment
            role_assignment = RoleAssignment.objects.filter(user=request.user, role=UserAccount.Role.PROCUREMENT_DEPARTMENT).first()
            if role_assignment and role_assignment.company:
                company = role_assignment.company
            elif request.user.company:
                company = request.user.company
        
        if not company:
            # Fall back to suppliers linked to user's assigned projects' companies
            company_ids = request.user.accessible_projects.values_list('company_id', flat=True)
            if not company_ids:
                return Response([], status=status.HTTP_200_OK)
            suppliers = CompanySupplier.objects.select_related('supplier', 'supplier__user').filter(company_id__in=company_ids).distinct().order_by('-created_at')
            serializer = CompanySupplierSerializer(suppliers, many=True, context={'request': request})
            return Response(serializer.data, status=status.HTTP_200_OK)
        
        # Also get supplier IDs linked via quotations for this company's projects
        quoted_supplier_ids = Quotation.objects.filter(
            project__company=company,
            supplier__isnull=False
        ).values_list('supplier_id', flat=True).distinct()
        
        # Merge both sets
        from django.db.models import Q
        suppliers = CompanySupplier.objects.select_related('supplier', 'supplier__user').filter(
            Q(company=company) | Q(id__in=quoted_supplier_ids)
        ).distinct().order_by('-created_at')
        
        serializer = CompanySupplierSerializer(suppliers, many=True, context={'request': request})
        return Response(serializer.data, status=status.HTTP_200_OK)


class SupplierInviteView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=InviteSupplierSerializer, responses={201: dict})
    def post(self, request):
        # Only procurement_department role can invite suppliers
        is_procurement = request.user.role == UserAccount.Role.PROCUREMENT_DEPARTMENT
        if not is_procurement:
            # Check if user has a procurement role assignment (multi-role user)
            is_procurement = RoleAssignment.objects.filter(
                user=request.user, role=UserAccount.Role.PROCUREMENT_DEPARTMENT
            ).exists()

        if not is_procurement:
            return Response(
                {"detail": "Only Procurement Department users can invite suppliers."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Get company from role assignment or user.company
        role_assignment = RoleAssignment.objects.filter(
            user=request.user, role=UserAccount.Role.PROCUREMENT_DEPARTMENT
        ).first()
        if role_assignment and role_assignment.company:
            company = role_assignment.company
        else:
            company = request.user.company

        if not company:
            return Response(
                {"detail": "User is not associated with a company."},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = InviteSupplierSerializer(data=request.data)
        if serializer.is_valid():
            email = serializer.validated_data['email'].lower().strip()
            company_name = serializer.validated_data['company_name'].strip()

            # Check if user exists; if not, create a supplier user account
            user = UserAccount.objects.filter(email=email).first()
            created_user = False
            if not user:
                user = UserAccount.objects.create_user(
                    email=email,
                    role=UserAccount.Role.SUPPLIER,
                    is_active=True
                )
                created_user = True

            # Create or get supplier profile for this user
            supplier_profile, _ = SupplierProfile.objects.get_or_create(
                user=user,
                defaults={'company_name': company_name}
            )
            if company_name and not supplier_profile.company_name:
                supplier_profile.company_name = company_name
                supplier_profile.save(update_fields=['company_name'])

            # Find or create CompanySupplier relationship
            company_supplier = CompanySupplier.objects.filter(
                company=company,
                supplier=supplier_profile
            ).first()

            if company_supplier and company_supplier.status == CompanySupplier.Status.ACTIVE:
                return Response(
                    {"detail": "This supplier is already linked and active for your company."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if not company_supplier:
                company_supplier = CompanySupplier.objects.create(
                    company=company,
                    supplier=supplier_profile,
                    status=CompanySupplier.Status.PENDING,
                    invited_by=request.user,
                    invited_at=timezone.now(),
                    eom_payment_terms=30,
                    credit_limit=0.00
                )
            else:
                company_supplier.status = CompanySupplier.Status.PENDING
                company_supplier.invited_by = request.user
                company_supplier.invited_at = timezone.now()
                company_supplier.save(update_fields=['status', 'invited_by', 'invited_at'])

            # Expire previous pending invitations for this company supplier
            SupplierInvitation.objects.filter(
                company=company,
                company_supplier=company_supplier,
                status=SupplierInvitation.Status.PENDING
            ).update(status=SupplierInvitation.Status.EXPIRED)

            import uuid
            token_uuid = uuid.uuid4()
            token = str(token_uuid)

            invitation = SupplierInvitation.objects.create(
                company=company,
                company_supplier=company_supplier,
                email=email,
                supplier_name=company_name,
                token=token,
                status=SupplierInvitation.Status.PENDING,
                invited_by=request.user,
                expires_at=timezone.now() + timezone.timedelta(days=7),
            )

            # Mirror to generic Invitation table for backwards compatibility
            Invitation.objects.filter(
                email=email,
                company=company,
                role=UserAccount.Role.SUPPLIER,
                status=Invitation.Status.PENDING
            ).update(status=Invitation.Status.EXPIRED)

            Invitation.objects.create(
                email=email,
                role=UserAccount.Role.SUPPLIER,
                company=company,
                invited_by=request.user,
                token=token_uuid,
                status=Invitation.Status.PENDING,
                expires_at=timezone.now() + timezone.timedelta(days=7),
            )

            # Build invitation link
            frontend_url = get_frontend_url(request)
            invitation_link = f"{frontend_url}/supplier/invitation/{invitation.token}"

            subject = f"You have been invited by {company.company_name} as a Supplier"
            message = (
                f"Hello,\n\n"
                f"You have been invited as a Supplier for {company.company_name}.\n"
                f"Please use the following link to accept your invitation and access the Supplier Portal:\n"
                f"{invitation_link}\n\n"
                f"This link will expire in 7 days.\n\n"
                f"Thank you."
            )

            html_message = render_to_string('emails/invite_email.html', {
                'role_display': 'Supplier',
                'company_name': company.company_name,
                'invitation_link': invitation_link,
            })

            try:
                send_mail(
                    subject,
                    message,
                    get_default_from_email(),
                    [email],
                    fail_silently=False,
                    html_message=html_message,
                )
            except Exception as e:
                # Log email failure but proceed
                pass

            return Response({
                "detail": "Supplier invited successfully.",
                "supplier": CompanySupplierSerializer(company_supplier, context={'request': request}).data,
                "invitation_token": token,
                "invitation_link": invitation_link,
                "is_new_supplier": created_user,
            }, status=status.HTTP_201_CREATED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ProcurementSupplierInvoiceListView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: ProcurementSupplierInvoiceSerializer(many=True)})
    def get(self, request):
        company = None
        if request.user.role == UserAccount.Role.ADMIN:
            company = request.user.company
        elif request.user.role == UserAccount.Role.SUPER_ADMIN:
            invoices = SupplierInvoice.objects.select_related(
                "company", "company_supplier", "company_supplier__supplier", "company_supplier__supplier__user"
            ).all().order_by("-created_at")
            return Response(ProcurementSupplierInvoiceSerializer(invoices, many=True, context={'request': request}).data, status=status.HTTP_200_OK)
        else:
            role_assignment = RoleAssignment.objects.filter(user=request.user, role=UserAccount.Role.PROCUREMENT_DEPARTMENT).first()
            if role_assignment and role_assignment.company:
                company = role_assignment.company
            elif request.user.company:
                company = request.user.company

        if not company:
            return Response([], status=status.HTTP_200_OK)

        invoices = SupplierInvoice.objects.select_related(
            "company", "company_supplier", "company_supplier__supplier", "company_supplier__supplier__user"
        ).filter(company=company).order_by("-created_at")

        serializer = ProcurementSupplierInvoiceSerializer(invoices, many=True, context={'request': request})
        return Response(serializer.data, status=status.HTTP_200_OK)


class ProcurementSupplierInvoiceDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: ProcurementSupplierInvoiceSerializer})
    def patch(self, request, pk):
        company = None
        if request.user.role == UserAccount.Role.ADMIN:
            company = request.user.company
        elif request.user.role == UserAccount.Role.SUPER_ADMIN:
            pass
        else:
            role_assignment = RoleAssignment.objects.filter(user=request.user, role=UserAccount.Role.PROCUREMENT_DEPARTMENT).first()
            if role_assignment and role_assignment.company:
                company = role_assignment.company
            elif request.user.company:
                company = request.user.company

        try:
            if company:
                invoice = SupplierInvoice.objects.select_related(
                    "company", "company_supplier", "company_supplier__supplier", "company_supplier__supplier__user"
                ).get(id=pk, company=company)
            else:
                invoice = SupplierInvoice.objects.select_related(
                    "company", "company_supplier", "company_supplier__supplier", "company_supplier__supplier__user"
                ).get(id=pk)
        except SupplierInvoice.DoesNotExist:
            return Response({"detail": "Invoice not found."}, status=status.HTTP_404_NOT_FOUND)

        new_status = request.data.get("status")
        comments = request.data.get("procurement_comments")
        previous_status = invoice.status

        if new_status:
            if new_status == SupplierInvoice.Status.PAID:
                return Response(
                    {"detail": "Only the finance department can mark an invoice as paid."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if new_status not in [
                SupplierInvoice.Status.SUBMITTED,
                SupplierInvoice.Status.PROCESSING,
                SupplierInvoice.Status.APPROVED,
                SupplierInvoice.Status.REJECTED,
            ]:
                return Response({"detail": "Invalid invoice status."}, status=status.HTTP_400_BAD_REQUEST)
            invoice.status = new_status
        if comments is not None:
            invoice.procurement_comments = comments

        invoice.processed_by = request.user
        invoice.processed_at = timezone.now()
        invoice.save()

        # Notify supplier when invoice is approved or rejected
        if new_status in (SupplierInvoice.Status.APPROVED, SupplierInvoice.Status.REJECTED):
            try:
                from django.core.mail import send_mail
                from django.utils.html import escape
                supplier_emails = []
                sp = invoice.company_supplier.supplier if invoice.company_supplier else None
                if sp and sp.user and sp.user.email:
                    supplier_emails.append(sp.user.email)
                    for extra in (sp.additional_emails or []):
                        if extra and extra.lower() not in [e.lower() for e in supplier_emails]:
                            supplier_emails.append(extra)
                if supplier_emails:
                    status_label = "Approved" if new_status == SupplierInvoice.Status.APPROVED else "Rejected"
                    subject = f"Supplier Invoice {invoice.invoice_number} {status_label}"
                    comment_text = (comments if comments is not None else invoice.procurement_comments) or ""
                    message = (
                        f"Hello,\n\n"
                        f"Your invoice {invoice.invoice_number} has been {status_label.lower()} by {invoice.company.company_name}.\n"
                        + (f"Procurement comment: {comment_text}\n" if comment_text else "")
                        + "\nThank you."
                    )
                    html = f"""
                    <div style="font-family: Arial, Helvetica, sans-serif; color: #111; max-width: 600px; margin: 0 auto;">
                      <h2 style="color: {'#16a34a' if new_status == SupplierInvoice.Status.APPROVED else '#dc2626'};">Invoice {status_label}</h2>
                      <p>Hello,</p>
                      <p>Your invoice <strong>{escape(invoice.invoice_number)}</strong> has been <strong>{status_label.lower()}</strong> by {escape(invoice.company.company_name)}.</p>
                      {f'<p><strong>Procurement comment:</strong></p><div style="background:#f5f5f5;border-left:4px solid {"#16a34a" if new_status == SupplierInvoice.Status.APPROVED else "#dc2626"};padding:12px;white-space:pre-wrap;">{escape(str(comment_text))}</div>' if comment_text else ''}
                      <p>Thank you.</p>
                    </div>
                    """
                    send_mail(subject, message, get_default_from_email(), supplier_emails, fail_silently=True, html_message=html)
            except Exception as e:
                print(f"Error sending supplier invoice status email: {e}")

        return Response(ProcurementSupplierInvoiceSerializer(invoice, context={'request': request}).data, status=status.HTTP_200_OK)

class ProcurementProjectListView(APIView):

    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: dict})
    def get(self, request):
        if request.user.role == UserAccount.Role.ADMIN:
            projects = Project.objects.filter(company=request.user.company)
            serializer = ProjectNestedSerializer(projects, many=True)
            return Response(serializer.data, status=status.HTTP_200_OK)

        # Fetch projects the user is explicitly assigned to
        projects = request.user.accessible_projects
        if not projects.exists():
            return Response([], status=status.HTTP_200_OK)
            
        serializer = ProjectNestedSerializer(projects, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class QuotationViewSet(viewsets.ModelViewSet):
    serializer_class = QuotationSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None
    # Provide a base queryset so drf-spectacular can derive the id type (<int:id>).
    # The actual filtering is done in get_queryset() at runtime.
    queryset = Quotation.objects.none()

    def get_queryset(self):
        user = self.request.user
        qs = Quotation.objects.none()

        if user.role == UserAccount.Role.ADMIN:
            qs = Quotation.objects.filter(project__company=user.company)
        elif user.role == UserAccount.Role.SUPER_ADMIN:
            qs = Quotation.objects.all()
        else:
            # Allow suppliers to see their quotations
            from app.account.models import SupplierProfile
            is_supplier = (
                user.role == UserAccount.Role.SUPPLIER
                or SupplierProfile.objects.filter(user=user).exists()
                or RoleAssignment.objects.filter(user=user, role=UserAccount.Role.SUPPLIER).exists()
            )
            if is_supplier:
                from django.db.models import Q
                company_id = self.request.headers.get("X-Company-ID") or self.request.query_params.get("company_id")
                qs = Quotation.objects.filter(
                    Q(supplier__supplier__user=user) |
                    Q(supplier_email__icontains=user.email)
                )
                if company_id:
                    qs = qs.filter(Q(project__company_id=company_id) | Q(supplier__company_id=company_id))
            else:
                # Company staff (Contracts Manager, Procurement Dept, Commercial Dept, etc.)
                role_assignment = RoleAssignment.objects.filter(
                    user=user, 
                    role=UserAccount.Role.PROCUREMENT_DEPARTMENT
                ).first()
                company = (role_assignment.company if role_assignment else None) or user.company
                if company:
                    qs = Quotation.objects.filter(project__company=company)
                assigned_qs = Quotation.objects.filter(project__in=user.accessible_projects)
                if company:
                    assigned_qs = assigned_qs.filter(project__company=company)
                qs = (qs | assigned_qs).distinct()

        # Filter by project if provided in query params
        params = getattr(self.request, 'query_params', getattr(self.request, 'GET', {}))
        project_param = params.get('project') or params.get('project_id')
        if project_param and project_param not in ('undefined', 'null', 'all'):
            qs = qs.filter(project_id=project_param)

        return qs.order_by("-created_at")

    def _send_po_email(self, quotation, request, additional_emails=None, comments=None):
        """Generate and email the Purchase Order PDF to the quotation supplier."""
        try:
            from .pdf_utils import generate_quotation_pdf
            from django.core.mail import EmailMultiAlternatives
            from core.utils import get_frontend_url, get_default_from_email
            from django.utils.html import escape
            import os

            logo_path = None
            company = request.user.company
            if not company or not company.company_logo:
                from app.account.models import Company
                company = Company.objects.exclude(company_logo='').first()

            if company and company.company_logo:
                try:
                    logo_path = company.company_logo.path
                except Exception:
                    pass

            if not logo_path:
                base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                candidate = os.path.join(base_dir, "app", "static", "logo.png")
                if os.path.exists(candidate):
                    logo_path = candidate

            pdf_bytes = generate_quotation_pdf(
                quotation,
                logo_path=logo_path,
                document_title="PURCHASE ORDER",
                comments=comments,
            )

            email_to = quotation.supplier_email
            if not email_to and quotation.supplier and quotation.supplier.supplier:
                email_to = quotation.supplier.supplier.user.email

            recipients = [e.strip() for e in (email_to or "").split(",") if e.strip()]
            if additional_emails:
                if isinstance(additional_emails, str):
                    extras = [e.strip() for e in additional_emails.split(",") if e.strip()]
                else:
                    extras = [str(e).strip() for e in additional_emails if str(e).strip()]
                for e in extras:
                    if e not in recipients:
                        recipients.append(e)

            if recipients:
                frontend_url = get_frontend_url(request)
                portal_link = f"{frontend_url}/supplier"
                requesting_company = (
                    quotation.project.company.company_name
                    if quotation.project and quotation.project.company
                    else (company.company_name if company else "Tresta")
                )
                subject = f"Purchase Order {quotation.quote_ref} from {requesting_company}"
                message = (
                    f"Hello,\n\n"
                    f"Please find attached Purchase Order ({quotation.quote_ref}) from {requesting_company}.\n"
                    f"Please find the PO attached.\n\n"
                    f"Comments: {comments or '—'}\n\n"
                    f"You can view your POs and submit Call Offs or Invoices via your Supplier Portal:\n"
                    f"{portal_link}\n\n"
                    f"Thank you."
                )
                html_message = f"""
                <div style="font-family: Arial, Helvetica, sans-serif; color: #111; max-width: 600px; margin: 0 auto;">
                  <h2 style="color: #1e3a5f;">Purchase Order {escape(quotation.quote_ref)}</h2>
                  <p>Hello,</p>
                  <p><strong>{escape(str(requesting_company))}</strong> has issued Purchase Order <strong>{escape(quotation.quote_ref)}</strong>. Please find the Purchase Order PDF attached.</p>
                  {f'<p><strong>Comments:</strong></p><div style="background:#f5f5f5;border-left:4px solid #2563eb;padding:12px;white-space:pre-wrap;">{escape(str(comments))}</div>' if comments else ''}
                  <p>You can view your POs and submit Call Offs or Invoices via your <a href="{portal_link}" style="color:#2563eb;">Supplier Portal</a>.</p>
                  <p>Thank you,<br/>{escape(str(requesting_company))}</p>
                </div>
                """
                email = EmailMultiAlternatives(
                    subject,
                    message,
                    get_default_from_email(),
                    recipients,
                )
                email.attach(f"PurchaseOrder_{quotation.quote_ref}.pdf", pdf_bytes, "application/pdf")
                email.attach_alternative(html_message, "text/html")
                email.send(fail_silently=True)
        except Exception as e:
            print(f"Error sending PO email: {e}")

    @action(detail=True, methods=['patch'])
    def approve(self, request, pk=None):
        quotation = self.get_object()
        if quotation.status == Quotation.Status.APPROVED:
            return Response({"detail": "Quotation is already approved."}, status=status.HTTP_400_BAD_REQUEST)

        has_supplier_response = bool(quotation.supplier_quote_pdf) or any(
            item.supplier_price is not None for item in quotation.line_items.all()
        )
        if not has_supplier_response:
            return Response(
                {"detail": "Cannot approve a quotation without a supplier response."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Recalculate quote_total from line items (supplier_price takes precedence over each)
        import decimal
        total = decimal.Decimal('0.0')
        for item in quotation.line_items.all():
            price = item.supplier_price if item.supplier_price is not None else item.each
            discount = item.discount or decimal.Decimal('0.0')
            qty = item.qty or decimal.Decimal('1.0')
            line_total = float(qty) * float(price) * (1.0 - (float(discount) / 100.0))
            total += decimal.Decimal(str(round(line_total, 2)))

        quotation.quote_total = total
        quotation.status = Quotation.Status.APPROVED
        quotation.fully_approved = True
        quotation.save(update_fields=['status', 'quote_total', 'fully_approved'])

        # Notify the supplier that their quotation has been approved (no PO yet).
        try:
            from django.core.mail import send_mail
            from django.utils.html import escape
            from core.utils import get_frontend_url, get_default_from_email
            email_to = quotation.supplier_email
            if not email_to and quotation.supplier and quotation.supplier.supplier:
                email_to = quotation.supplier.supplier.user.email
            recipients = [e.strip() for e in (email_to or "").split(",") if e.strip()]
            if recipients:
                requesting_company = (
                    quotation.project.company.company_name
                    if quotation.project and quotation.project.company
                    else (request.user.company.company_name if request.user.company else "Tresta")
                )
                requesting_company = str(requesting_company or "Tresta")
                frontend_url = get_frontend_url(request)
                portal_link = f"{frontend_url}/supplier"
                subject = f"Quotation {quotation.quote_ref} Approved"
                message = (
                    f"Hello,\n\n"
                    f"Your quotation {quotation.quote_ref} for project {quotation.project.project_name} "
                    f"has been approved by {requesting_company}.\n\n"
                    f"Thank you."
                )
                html = f"""
                <div style="font-family: Arial, Helvetica, sans-serif; color: #111; max-width: 600px; margin: 0 auto;">
                  <h2 style="color: #1e3a5f;">Quotation Approved</h2>
                  <p>Hello,</p>
                  <p>Your quotation <strong>{escape(quotation.quote_ref)}</strong> for project <strong>{escape(quotation.project.project_name if quotation.project else '')}</strong> has been approved by <strong>{escape(requesting_company)}</strong>.</p>
                  <p>You can view your quotation in the <a href="{portal_link}" style="color:#2563eb;">Supplier Portal</a>.</p>
                  <p>Thank you,<br/>{escape(requesting_company)}</p>
                </div>
                """
                send_mail(subject, message, get_default_from_email(), recipients, fail_silently=True, html_message=html)
        except Exception as e:
            print(f"Error sending quotation approval email: {e}")

        serializer = self.get_serializer(quotation)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'])
    def create_po(self, request, pk=None):
        """Create and email a PO for an already-approved quotation."""
        quotation = self.get_object()
        if quotation.status != Quotation.Status.APPROVED:
            return Response(
                {"detail": "Quotation must be approved before a PO can be created."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if quotation.po_created:
            return Response(
                {"detail": "A Purchase Order has already been created for this quotation."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from django.utils import timezone
        quotation.po_created = True
        quotation.date_po_created = timezone.now().date()
        comments = request.data.get('comments') or ''
        additional_emails = request.data.get('additional_emails') or []
        if comments:
            quotation.procurement_comments = comments
        quotation.save(update_fields=['po_created', 'date_po_created', 'procurement_comments'])

        self._send_po_email(
            quotation,
            request,
            additional_emails=additional_emails,
            comments=comments,
        )

        return Response(self.get_serializer(quotation).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'])
    def remind(self, request, pk=None):
        """Send an RFQ reminder email to the supplier(s)."""
        from django.core.mail import send_mail
        from core.utils import get_frontend_url, get_default_from_email

        quotation = self.get_object()
        email_to = quotation.supplier_email
        if not email_to and quotation.supplier and quotation.supplier.supplier:
            email_to = quotation.supplier.supplier.user.email

        recipients = [e.strip() for e in (email_to or "").split(",") if e.strip()]
        if not recipients:
            return Response(
                {"detail": "No supplier email is set for this quotation."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        frontend_url = get_frontend_url(request)
        portal_link = f"{frontend_url}/supplier"
        supplier_link = (
            f"{frontend_url}/supplier-quote/{quotation.supplier_token}"
            if quotation.supplier_token
            else portal_link
        )
        requesting_company = (
            quotation.project.company.company_name
            if quotation.project and quotation.project.company
            else (request.user.company.company_name if request.user.company else "Tresta")
        )
        requesting_company = str(requesting_company or "Tresta")
        subject = f"Reminder: Request for Quotation {quotation.quote_ref} from {requesting_company}"
        message = (
            f"Hello,\n\n"
            f"This is a reminder from {requesting_company} to submit your pricing for Request for Quotation {quotation.quote_ref}"
            f" for project {quotation.project.project_name}.\n\n"
            f"Submit your quote using your direct quotation link:\n{supplier_link}\n\n"
            f"Or sign in to the Supplier Portal:\n{portal_link}\n\n"
            f"Thank you."
        )
        from django.utils.html import escape
        html_message = f"""
        <div style="font-family: Arial, Helvetica, sans-serif; color: #111; max-width: 600px; margin: 0 auto;">
          <h2 style="color: #1e3a5f;">Reminder: Request for Quotation {escape(quotation.quote_ref)}</h2>
          <p>Hello,</p>
          <p><strong>{escape(requesting_company)}</strong> is awaiting your pricing for Request for Quotation <strong>{escape(quotation.quote_ref)}</strong> for project <strong>{escape(quotation.project.project_name)}</strong>.</p>
          <p style="margin: 24px 0;">
            <a href="{supplier_link}" style="background-color:#2563eb;color:#ffffff;padding:12px 20px;text-decoration:none;border-radius:6px;display:inline-block;font-weight:bold;">
              Submit Your Quotation
            </a>
          </p>
          <p>Supplier Portal: <a href="{portal_link}" style="color:#2563eb;">{escape(portal_link)}</a></p>
          <p style="font-size:12px;color:#555;">Direct quote link: <a href="{supplier_link}" style="color:#2563eb;">{escape(supplier_link)}</a></p>
          <p>Thank you,<br/>{escape(requesting_company)}</p>
        </div>
        """
        try:
            send_mail(
                subject,
                message,
                get_default_from_email(),
                recipients,
                fail_silently=False,
                html_message=html_message,
            )
        except Exception as exc:
            return Response(
                {"detail": f"Failed to send reminder: {exc}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response({"detail": "Reminder sent successfully."}, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"])
    def toggle_signature(self, request, pk=None):
        quotation = self.get_object()
        user = request.user
        role = user.role
        
        if role == "managers":
            role = "manager"
            
        ROLE_TO_FIELD = {
            "procurement_department": ("sig_procurement_department", "sig_procurement_department_date"),
            "contracts_manager": ("sig_contracts_manager", "sig_contracts_manager_date"),
            "project_director": ("sig_project_director", "sig_project_director_date"),
            "managing_director": ("sig_managing_director", "sig_managing_director_date"),
            "commercial_department": ("sig_commercial_department", "sig_commercial_department_date"),
        }
        
        if role not in ROLE_TO_FIELD:
            return Response({"error": "Your role is not permitted to sign purchase orders."}, status=status.HTTP_403_FORBIDDEN)
            
        approve = request.data.get("approve", True)
        sig_field, date_field = ROLE_TO_FIELD[role]
        
        setattr(quotation, sig_field, approve)
        
        import datetime
        setattr(quotation, date_field, datetime.date.today() if approve else None)
        
        quotation.save()
        
        serializer = self.get_serializer(quotation)
        return Response(serializer.data)

    def perform_create(self, serializer):
        quotation = serializer.save(created_by=self.request.user)

        # Manual PO creation (from an uploaded supplier quote) should email the Purchase Order,
        # not an RFQ request.
        if getattr(quotation, 'po_created', False):
            self._send_po_email(quotation, self.request)
            return
        
        # Generate PDF and send email
        try:
            from .pdf_utils import generate_quotation_pdf
            from django.core.mail import EmailMultiAlternatives
            from django.conf import settings
            from django.utils.html import escape
            import os
            
            logo_path = None
            base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            candidate = os.path.join(base_dir, "app", "static", "logo.png")
            if os.path.exists(candidate):
                logo_path = candidate
                
            pdf_bytes = generate_quotation_pdf(quotation, logo_path=logo_path)
            
            # Use serializer data to get fallback email if needed
            email_to = quotation.supplier_email
            if not email_to and quotation.supplier and quotation.supplier.supplier:
                email_to = quotation.supplier.supplier.user.email
                
            if email_to:
                requesting_company = (
                    quotation.project.company.company_name
                    if quotation.project and quotation.project.company
                    else getattr(getattr(self.request, "user", None), "company", None)
                )
                if not requesting_company:
                    requesting_company = "Tresta"
                requesting_company = str(requesting_company)

                frontend_url = get_frontend_url(getattr(self, 'request', None))
                supplier_link = f"{frontend_url}/supplier-quote/{quotation.supplier_token}"
                portal_link = f"{frontend_url}/supplier"
                
                subject = f"Request for Quotation {quotation.quote_ref} from {requesting_company}"
                message = (
                    f"Hello,\n\n"
                    f"{requesting_company} has sent you a Request for Quotation ({quotation.quote_ref}) for project {quotation.project.project_name if quotation.project else ''}.\n"
                    f"Please find the RFQ PDF attached.\n\n"
                    f"Submit your pricing directly using your secure quote link:\n"
                    f"{supplier_link}\n\n"
                    f"Or sign in to your Supplier Portal:\n"
                    f"{portal_link}\n\n"
                    f"Thank you.\n"
                    f"{requesting_company}"
                )
                html_message = f"""
                <div style="font-family: Arial, Helvetica, sans-serif; color: #111; max-width: 600px; margin: 0 auto;">
                  <h2 style="color: #1e3a5f;">Request for Quotation {escape(quotation.quote_ref)}</h2>
                  <p>Hello,</p>
                  <p><strong>{escape(requesting_company)}</strong> has sent you a Request for Quotation for project <strong>{escape(quotation.project.project_name if quotation.project else '')}</strong>. Please find the RFQ PDF attached.</p>
                  <p style="margin: 24px 0;">
                    <a href="{supplier_link}" style="background-color:#2563eb;color:#ffffff;padding:12px 20px;text-decoration:none;border-radius:6px;display:inline-block;font-weight:bold;">
                      Submit Your Quotation
                    </a>
                  </p>
                  <p>Or open your Supplier Portal: <a href="{portal_link}" style="color:#2563eb;">{escape(portal_link)}</a></p>
                  <p style="font-size:12px;color:#555;">Direct quote link: <a href="{supplier_link}" style="color:#2563eb;">{escape(supplier_link)}</a></p>
                  <p>Thank you,<br/>{escape(requesting_company)}</p>
                </div>
                """
                
                recipients = [e.strip() for e in email_to.split(",") if e.strip()]
                if recipients:
                    email = EmailMultiAlternatives(
                        subject,
                        message,
                        get_default_from_email(),
                        recipients
                    )
                    email.attach(f"Quotation_{quotation.quote_ref}.pdf", pdf_bytes, "application/pdf")
                    email.attach_alternative(html_message, "text/html")
                    email.send(fail_silently=True)
                
        except Exception as e:
            print(f"Error sending quotation email: {e}")

    def create(self, request, *args, **kwargs):
        raw_data = request.data
        if hasattr(raw_data, 'getlist'):
            # Multipart/urlencoded QueryDict -> plain dict so parsed JSON lists are preserved
            data = {key: raw_data.get(key) for key in raw_data.keys()}
        else:
            data = raw_data.copy()
        
        # Support multipart form-data with line_items JSON string
        if isinstance(data.get('line_items'), str):
            import json as _json
            try:
                data['line_items'] = _json.loads(data.get('line_items'))
            except Exception:
                return Response({"error": "Invalid line_items JSON"}, status=status.HTTP_400_BAD_REQUEST)

        # Collect per-line procurement attachment uploads: line_file_<index>
        line_files = {}
        for key in request.FILES.keys():
            if key.startswith('line_file_'):
                try:
                    line_files[int(key.replace('line_file_', ''))] = request.FILES[key]
                except ValueError:
                    pass
        
        supplier_id = data.get('supplier')
        supplier_name = data.get('supplier_name')
        supplier_email = data.get('supplier_email')

        # If a registered supplier was selected without an explicit email/name,
        # pull them from their CompanySupplier / SupplierProfile record.
        if supplier_id and str(supplier_id).lower() not in ("null", "undefined", "unregistered", ""):
            try:
                from app.account.models import CompanySupplier
                cs = CompanySupplier.objects.select_related('supplier__user').get(id=supplier_id)
                if not supplier_email and cs.supplier and cs.supplier.user:
                    data['supplier_email'] = cs.supplier.user.email
                    supplier_email = cs.supplier.user.email
                if not supplier_name and cs.supplier:
                    data['supplier_name'] = cs.supplier.company_name
                    supplier_name = cs.supplier.company_name
            except Exception:
                pass
        
        # If supplier is not provided or empty string / null / unregistered
        if not supplier_id or str(supplier_id).lower() in ("null", "undefined", "unregistered", ""):
            data['supplier'] = None
            if not supplier_name and supplier_email:
                first_email = supplier_email.split(',')[0].strip()
                supplier_name = first_email.split('@')[0].replace('.', ' ').replace('_', ' ').replace('-', ' ').title()
                data['supplier_name'] = supplier_name
            elif supplier_name:
                data['supplier_name'] = supplier_name

            # If we have email and/or name, try to auto-associate with CompanySupplier if possible
            company = None
            project_id = data.get('project')
            if project_id and str(project_id).lower() not in ("null", "undefined", "all", ""):
                proj = Project.objects.filter(id=project_id).first()
                if proj:
                    company = proj.company
            if not company:
                if request.user.role == UserAccount.Role.ADMIN:
                    company = request.user.company
                else:
                    role_assignment = RoleAssignment.objects.filter(user=request.user, role=UserAccount.Role.PROCUREMENT_DEPARTMENT).first()
                    company = (role_assignment.company if role_assignment else None) or request.user.company

            if company and supplier_email:
                first_email = supplier_email.split(',')[0].strip()
                if "@" in first_email:
                    try:
                        clean_email = first_email.lower()
                        user, _ = UserAccount.objects.get_or_create(
                            email=clean_email,
                            defaults={
                                'role': UserAccount.Role.SUPPLIER,
                                'is_active': True,
                                'first_name': supplier_name or clean_email.split('@')[0],
                                'last_name': 'Supplier'
                            }
                        )
                        from app.account.models import SupplierProfile, CompanySupplier
                        supplier_profile, _ = SupplierProfile.objects.get_or_create(
                            user=user,
                            defaults={'company_name': supplier_name or clean_email}
                        )
                        company_supplier, _ = CompanySupplier.objects.get_or_create(
                            company=company,
                            supplier=supplier_profile,
                            defaults={'eom_payment_terms': 30, 'credit_limit': 0.00}
                        )
                        data['supplier'] = str(company_supplier.id)
                    except Exception as e:
                        print(f"Notice: CompanySupplier auto-create skipped: {e}")
                        data['supplier'] = None
                else:
                    data['supplier'] = None

        # Set modified data for serializer
        serializer = self.get_serializer(
            data=data,
            context={**self.get_serializer_context(), "line_files": line_files},
        )
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    @action(detail=True, methods=['post'], url_path='send-to-email')
    def send_to_email(self, request, pk=None):
        """Create a new quotation request for the same scope sent to another email."""
        quotation = self.get_object()
        email = str(request.data.get('email') or '').strip()
        if not email or '@' not in email:
            return Response({"error": "A valid email address is required."}, status=status.HTTP_400_BAD_REQUEST)

        supplier_name = str(request.data.get('supplier_name') or '').strip()
        if not supplier_name:
            supplier_name = email.split('@')[0].replace('.', ' ').replace('_', ' ').replace('-', ' ').title()

        from .models import QuotationLineItem
        new_quotation = Quotation.objects.create(
            project=quotation.project,
            main_folder=quotation.main_folder,
            sub_folder=quotation.sub_folder,
            variation_ref=quotation.variation_ref,
            supplier_name=supplier_name,
            supplier_email=email,
            date_of_quote=quotation.date_of_quote,
            status=Quotation.Status.PENDING,
            created_by=request.user,
        )
        for item in quotation.line_items.all():
            QuotationLineItem.objects.create(
                quotation=new_quotation,
                description=item.description,
                qty=item.qty,
                discount=item.discount,
                per=item.per,
                each=item.each,
                comments=item.comments,
                procurement_attachment=item.procurement_attachment,
            )

        self._send_rfq_email(new_quotation, request)

        serializer = self.get_serializer(new_quotation)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def _send_rfq_email(self, quotation, request):
        try:
            from .pdf_utils import generate_quotation_pdf
            from django.core.mail import EmailMultiAlternatives
            from django.utils.html import escape
            from core.utils import get_frontend_url, get_default_from_email
            import os

            sender_company = request.user.company
            logo_path = None
            if sender_company and sender_company.company_logo:
                try:
                    logo_path = sender_company.company_logo.path
                except Exception:
                    pass
            if not logo_path:
                base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                candidate = os.path.join(base_dir, "app", "static", "logo.png")
                if os.path.exists(candidate):
                    logo_path = candidate

            pdf_bytes = generate_quotation_pdf(quotation, logo_path=logo_path)
            email_to = quotation.supplier_email
            if not email_to and quotation.supplier and quotation.supplier.supplier:
                email_to = quotation.supplier.supplier.user.email
            recipients = [e.strip() for e in (email_to or "").split(",") if e.strip()]
            if not recipients:
                return
            requesting_company = (
                quotation.project.company.company_name
                if quotation.project and quotation.project.company
                else (request.user.company.company_name if request.user.company else "Tresta")
            )
            requesting_company = str(requesting_company or "Tresta")
            frontend_url = get_frontend_url(request)
            supplier_link = f"{frontend_url}/supplier-quote/{quotation.supplier_token}"
            portal_link = f"{frontend_url}/supplier"
            subject = f"Request for Quotation {quotation.quote_ref} from {requesting_company}"
            message = (
                f"Hello,\n\n"
                f"{requesting_company} has sent you a Request for Quotation ({quotation.quote_ref}) for project {quotation.project.project_name if quotation.project else ''}.\n"
                f"Please find the RFQ PDF attached.\n\n"
                f"Submit your pricing directly using your secure quote link:\n{supplier_link}\n\n"
                f"Or sign in to your Supplier Portal:\n{portal_link}\n\n"
                f"Thank you.\n{requesting_company}"
            )
            html_message = f"""
            <div style="font-family: Arial, Helvetica, sans-serif; color: #111; max-width: 600px; margin: 0 auto;">
              <h2 style="color: #1e3a5f;">Request for Quotation {escape(quotation.quote_ref)}</h2>
              <p>Hello,</p>
              <p><strong>{escape(requesting_company)}</strong> has sent you a Request for Quotation for project <strong>{escape(quotation.project.project_name if quotation.project else '')}</strong>. Please find the RFQ PDF attached.</p>
              <p style="margin: 24px 0;">
                <a href="{supplier_link}" style="background-color:#2563eb;color:#ffffff;padding:12px 20px;text-decoration:none;border-radius:6px;display:inline-block;font-weight:bold;">Submit Your Quotation</a>
              </p>
              <p>Or open your Supplier Portal: <a href="{portal_link}" style="color:#2563eb;">{escape(portal_link)}</a></p>
              <p style="font-size:12px;color:#555;">Direct quote link: <a href="{supplier_link}" style="color:#2563eb;">{escape(supplier_link)}</a></p>
              <p>Thank you,<br/>{escape(requesting_company)}</p>
            </div>
            """
            email = EmailMultiAlternatives(subject, message, get_default_from_email(), recipients)
            email.attach(f"Quotation_{quotation.quote_ref}.pdf", pdf_bytes, "application/pdf")
            email.attach_alternative(html_message, "text/html")
            email.send(fail_silently=True)
        except Exception as e:
            print(f"Error sending RFQ email: {e}")

    @action(detail=True, methods=['post'])
    def request_requote(self, request, pk=None):
        quotation = self.get_object()
        comments = request.data.get('comments', '')

        # Create history snapshot
        from app.procurement_department.models import QuotationHistory
        snapshot_line_items = [
            {
                "description": item.description,
                "qty": str(item.qty),
                "per": item.per,
                "supplier_price": str(item.supplier_price) if item.supplier_price else None
            }
            for item in quotation.line_items.all()
        ]
        
        QuotationHistory.objects.create(
            quotation=quotation,
            message=comments,
            previous_total=quotation.quote_total,
            previous_pdf=quotation.supplier_quote_pdf if quotation.supplier_quote_pdf else None,
            previous_line_items=snapshot_line_items
        )

        # Reset quotation state
        quotation.status = Quotation.Status.PENDING
        quotation.requote_comments = comments
        quotation.quote_total = 0
        quotation.supplier_quote_pdf = None
        quotation.save()

        # Send email to supplier
        from django.core.mail import send_mail
        from django.conf import settings
        
        email_to = quotation.supplier_email
        if not email_to and quotation.supplier and quotation.supplier.supplier:
            email_to = quotation.supplier.supplier.user.email
            
        if email_to:
            frontend_url = get_frontend_url(request)
            supplier_link = f"{frontend_url}/supplier-quote/{quotation.supplier_token}"
            portal_link = f"{frontend_url}/supplier"
            requesting_company = (
                quotation.project.company.company_name
                if quotation.project and quotation.project.company
                else (request.user.company.company_name if request.user.company else "Tresta")
            )
            requesting_company = str(requesting_company or "Tresta")
            subject = f"Re-quote Requested: {quotation.quote_ref} from {requesting_company}"
            message = (
                f"Hello,\n\n"
                f"{requesting_company} has requested a re-quote for {quotation.quote_ref}.\n\n"
                f"Procurement feedback:\n{comments}\n\n"
                f"Please submit your revised pricing using your direct quote link:\n"
                f"{supplier_link}\n\n"
                f"Or sign in to your Supplier Portal:\n"
                f"{portal_link}\n\n"
                f"Thank you."
            )
            from django.utils.html import escape
            html_message = f"""
            <div style="font-family: Arial, Helvetica, sans-serif; color: #111; max-width: 600px; margin: 0 auto;">
              <h2 style="color: #1e3a5f;">Re-quote Requested: {escape(quotation.quote_ref)}</h2>
              <p>Hello,</p>
              <p><strong>{escape(requesting_company)}</strong> has requested a re-quote for <strong>{escape(quotation.quote_ref)}</strong>.</p>
              <p style="font-weight:800;font-size:16px;color:#b45309;">Procurement feedback:</p>
              <div style="background:#fff7ed;border-left:5px solid #f59e0b;padding:14px;white-space:pre-wrap;font-weight:700;color:#78350f;">{escape(str(comments or ''))}</div>
              <p style="margin: 24px 0;">
                <a href="{supplier_link}" style="background-color:#2563eb;color:#ffffff;padding:12px 20px;text-decoration:none;border-radius:6px;display:inline-block;font-weight:bold;">
                  Submit Revised Quotation
                </a>
              </p>
              <p>Supplier Portal: <a href="{portal_link}" style="color:#2563eb;">{escape(portal_link)}</a></p>
              <p style="font-size:12px;color:#555;">Direct quote link: <a href="{supplier_link}" style="color:#2563eb;">{escape(supplier_link)}</a></p>
              <p>Thank you,<br/>{escape(requesting_company)}</p>
            </div>
            """
            
            requote_recipients = [e.strip() for e in (email_to or "").split(",") if e.strip()]
            if requote_recipients:
                send_mail(
                    subject,
                    message,
                    get_default_from_email(),
                    requote_recipients,
                    fail_silently=True,
                    html_message=html_message,
                )

        serializer = self.get_serializer(quotation)
        return Response(serializer.data, status=status.HTTP_200_OK)


class ParsePOPDFView(APIView):
    """POST /procurement/po/parse-pdf/  → parse a supplier PDF and return structured data."""
    permission_classes = [IsAuthenticated]

    @extend_schema(request=dict, responses={200: dict})
    def post(self, request):
        uploaded = request.FILES.get("file")
        if not uploaded:
            return Response({"error": "No file uploaded."}, status=status.HTTP_400_BAD_REQUEST)

        if not uploaded.name.lower().endswith(".pdf"):
            return Response({"error": "Only PDF files are supported."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            from .pdf_utils import parse_po_pdf
            parsed = parse_po_pdf(uploaded)
            return Response(parsed, status=status.HTTP_200_OK)
        except Exception as exc:
            return Response({"error": str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class GenerateBrandedPOPDFView(APIView):
    """POST /procurement/po/generate-pdf/  → create a branded PDF and return it as a download."""
    permission_classes = [IsAuthenticated]

    @extend_schema(request=dict, responses={200: dict})
    def post(self, request):
        import json
        from django.http import HttpResponse

        try:
            parsed_data = request.data  # DRF parses JSON body
            if not isinstance(parsed_data, dict):
                return Response({"error": "Expected JSON body."}, status=status.HTTP_400_BAD_REQUEST)

            logo_path = None
            company = request.user.company
            
            # If current user has no company or company has no logo, get the first company that does
            if not company or not company.company_logo:
                from app.account.models import Company
                company = Company.objects.exclude(company_logo='').first()

            if company and company.company_logo:
                try:
                    logo_path = company.company_logo.path
                except Exception:
                    pass
            
            # Fallback to static logo if company logo not uploaded
            if not logo_path:
                import os
                base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                candidate = os.path.join(base_dir, "app", "static", "logo.png")
                if os.path.exists(candidate):
                    logo_path = candidate

            from .pdf_utils import generate_branded_po_pdf
            pdf_bytes = generate_branded_po_pdf(parsed_data, logo_path=logo_path)

            response = HttpResponse(pdf_bytes, content_type="application/pdf")
            ref = parsed_data.get("quotation_number", "PO")
            response["Content-Disposition"] = f'attachment; filename="PO_{ref}.pdf"'
            return response
        except Exception as exc:
            return Response({"error": str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

from rest_framework.permissions import AllowAny
from django.shortcuts import get_object_or_404
import json

class SupplierQuotationView(APIView):
    """
    GET /procurement/supplier-quote/<token>/ -> Returns quotation details
    PATCH /procurement/supplier-quote/<token>/ -> Update supplier prices & upload quote PDF
    """
    permission_classes = [AllowAny]

    @extend_schema(responses={200: dict})
    def get(self, request, token):
        quotation = get_object_or_404(Quotation, supplier_token=token)
        serializer = QuotationSerializer(quotation, context={"request": request})
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(request=dict, responses={200: dict})
    def patch(self, request, token):
        from .quote_response import apply_supplier_quote_response
        quotation = get_object_or_404(Quotation, supplier_token=token)

        try:
            apply_supplier_quote_response(quotation, request)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        quotation.refresh_from_db()
        serializer = QuotationSerializer(quotation, context={"request": request})
        return Response(serializer.data, status=status.HTTP_200_OK)

class CallOffListViewSet(viewsets.GenericViewSet, viewsets.mixins.ListModelMixin, viewsets.mixins.UpdateModelMixin):
    """
    Handles Call Off List logic:
    - GET list: returns QuotationLineItems for Approved Quotations
    - PATCH: allows toggling management_approved
    - POST (custom action): create a new OrderLineCallOff
    """
    from .serializers import CallOffLineItemSerializer
    serializer_class = CallOffLineItemSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None
    # Provide a base queryset so drf-spectacular can derive the id type (<int:id>).
    # The actual filtering is done in get_queryset() at runtime.
    queryset = Quotation.objects.none()

    def get_queryset(self):
        from .models import QuotationLineItem
        user = self.request.user
        
        # Base filter: Quotation must be approved and converted into a Purchase Order
        queryset = QuotationLineItem.objects.filter(
            quotation__status='Approved',
            quotation__po_created=True,
        )
        
        if user.role == UserAccount.Role.SUPER_ADMIN:
            qs = queryset
        elif user.role == UserAccount.Role.ADMIN:
            qs = queryset.filter(quotation__project__company=user.company)
        elif user.role == UserAccount.Role.PROCUREMENT_DEPARTMENT:
            role_assignment = RoleAssignment.objects.filter(
                user=user, 
                role=UserAccount.Role.PROCUREMENT_DEPARTMENT
            ).first()
            company = (role_assignment.company if role_assignment else None) or user.company
            user_qs = QuotationLineItem.objects.none()
            if company:
                user_qs = queryset.filter(quotation__project__company=company)
            assigned_qs = queryset.filter(quotation__project__in=user.accessible_projects)
            qs = (user_qs | assigned_qs).distinct()
            if company:
                qs = qs.filter(quotation__project__company=company)
        else:
            # Roles like contracts_manager, managers, supervisor, etc.
            # must only access line items for projects assigned to them
            qs = queryset.filter(quotation__project__in=user.accessible_projects)
            if user.company:
                qs = qs.filter(quotation__project__company=user.company)

        # Filter by project query param
        params = getattr(self.request, 'query_params', getattr(self.request, 'GET', {}))
        project_param = params.get('project') or params.get('project_id')
        if project_param and project_param not in ('undefined', 'null', 'all', ''):
            qs = qs.filter(quotation__project_id=project_param)
        elif not project_param or project_param in ('undefined', 'null', 'all', ''):
            # When viewing all accessible projects or no project param is provided:
            # Non-admins should strictly be restricted to their accessible projects
            if user.role not in (UserAccount.Role.ADMIN, UserAccount.Role.SUPER_ADMIN) and user.role != UserAccount.Role.PROCUREMENT_DEPARTMENT:
                qs = qs.filter(quotation__project__in=user.accessible_projects)
            elif user.role == UserAccount.Role.ADMIN and user.company:
                qs = qs.filter(quotation__project__company=user.company)

        return qs.select_related(
            'quotation', 'quotation__project', 'quotation__main_folder', 
            'quotation__sub_folder', 'quotation__supplier__supplier'
        ).prefetch_related('call_offs', 'call_offs__called_off_by', 'call_offs__approved_by')

    @action(detail=True, methods=['post'])
    def create_call_off(self, request, pk=None):
        from .models import OrderLineCallOff
        line_item = self.get_object()
        qty = request.data.get('qty')
        price = request.data.get('price')
        expected_delivery = request.data.get('expected_delivery_date')
        comments = request.data.get('comments') or ''
        call_off_ref = request.data.get('call_off_ref')
        
        if not qty or not price:
            return Response({"error": "qty and price are required"}, status=status.HTTP_400_BAD_REQUEST)
            
        # Convert empty strings to None for date
        if not expected_delivery:
            expected_delivery = None
            
        # Create the call off
        call_off = OrderLineCallOff.objects.create(
            line_item=line_item,
            call_off_ref=call_off_ref or "",
            qty=qty,
            price=price,
            expected_delivery_date=expected_delivery,
            comments=comments,
            called_off_by=request.user
            # approved_by can be set later depending on workflow
        )
        
        serializer = self.get_serializer(line_item)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class ApproveCallOffView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=dict, responses={200: dict})
    def post(self, request, pk):
        from django.core.mail import EmailMessage
        from django.template.loader import render_to_string
        from .models import OrderLineCallOff
        from .pdf_utils import generate_branded_call_off_pdf
        import traceback

        effective_role = request.headers.get("X-Active-Role") or request.user.role
        if effective_role != UserAccount.Role.PROCUREMENT_DEPARTMENT:
            return Response(
                {"detail": "Only the procurement department can approve call-offs."},
                status=status.HTTP_403_FORBIDDEN,
            )
        
        call_off = get_object_or_404(OrderLineCallOff, pk=pk)
        
        if call_off.approved_by:
            return Response({"detail": "Call Off is already approved."}, status=status.HTTP_400_BAD_REQUEST)
            
        # Mark as approved
        call_off.approved_by = request.user
        call_off.save()
        
        # Get details for PDF and Email
        line_item = call_off.line_item
        quotation = line_item.quotation
        company = request.user.company
        
        logo_path = None
        if not company or not company.company_logo:
            from app.account.models import Company
            company = Company.objects.exclude(company_logo='').first()

        if company and company.company_logo:
            try:
                logo_path = company.company_logo.path
            except Exception:
                pass
                
        if not logo_path:
            base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            candidate = os.path.join(base_dir, "app", "static", "logo.png")
            if os.path.exists(candidate):
                logo_path = candidate
                
        # Generate PDF
        pdf_bytes = generate_branded_call_off_pdf(call_off, logo_path=logo_path)
        
        # Prepare Email
        supplier_email = quotation.supplier_email
        if not supplier_email and quotation.supplier and quotation.supplier.supplier:
            supplier_email = quotation.supplier.supplier.user.email
            
        if supplier_email:
            context = {
                'call_off_ref': call_off.call_off_ref,
                'supplier_name': quotation.supplier.supplier.company_name if quotation.supplier else 'Supplier',
                'project_name': quotation.project.project_name,
                'po_ref': quotation.quote_ref,
                'description': line_item.description,
                'qty': call_off.qty,
                'expected_delivery': call_off.expected_delivery_date.strftime('%Y-%m-%d') if call_off.expected_delivery_date else 'Not specified',
                'comments': call_off.comments or 'None',
                'company_name': company.company_name if company else 'Tresta'
            }
            
            html_content = render_to_string('emails/call_off_email.html', context)
            
            email = EmailMessage(
                subject=f'New Call Off Order: {call_off.call_off_ref}',
                body=html_content,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[supplier_email],
            )
            email.content_subtype = 'html'
            email.attach(f'{call_off.call_off_ref}.pdf', pdf_bytes, 'application/pdf')
            try:
                email.send()
            except Exception as e:
                print(f"Error sending email: {e}")
                # Even if email fails, we consider it approved
        
        return Response({"detail": "Approved successfully."}, status=status.HTTP_200_OK)

class ApproveAllCallOffsView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=dict, responses={200: dict})
    def post(self, request, po_ref):
        from django.core.mail import EmailMessage
        from django.template.loader import render_to_string
        from .models import OrderLineCallOff
        from .pdf_utils import generate_combined_call_off_pdf

        effective_role = request.headers.get("X-Active-Role") or request.user.role
        if effective_role != UserAccount.Role.PROCUREMENT_DEPARTMENT:
            return Response(
                {"detail": "Only the procurement department can approve call-offs."},
                status=status.HTTP_403_FORBIDDEN,
            )
        
        # Get all pending call-offs for this PO
        pending_call_offs = OrderLineCallOff.objects.filter(
            line_item__quotation__quote_ref=po_ref,
            approved_by__isnull=True
        )
        
        if not pending_call_offs.exists():
            return Response({"detail": "No pending call-offs found for this PO."}, status=status.HTTP_400_BAD_REQUEST)
            
        # Extract quotation and company details from the first item
        first_call_off = pending_call_offs.first()
        quotation = first_call_off.line_item.quotation
        company = request.user.company
        
        logo_path = None
        if not company or not company.company_logo:
            from app.account.models import Company
            company = Company.objects.exclude(company_logo='').first()

        if company and company.company_logo:
            try:
                logo_path = company.company_logo.path
            except Exception:
                pass
                
        if not logo_path:
            import os
            base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            candidate = os.path.join(base_dir, "app", "static", "logo.png")
            if os.path.exists(candidate):
                logo_path = candidate

        # Generate combined PDF
        pdf_bytes = generate_combined_call_off_pdf(pending_call_offs, logo_path=logo_path)
        
        # Mark all as approved
        for call_off in pending_call_offs:
            call_off.approved_by = request.user
            call_off.save()
        
        # Prepare Email
        supplier_email = quotation.supplier_email
        if not supplier_email and quotation.supplier and quotation.supplier.supplier:
            supplier_email = quotation.supplier.supplier.user.email
            
        if supplier_email:
            # We'll pass the list of call_offs to the template
            context = {
                'po_ref': po_ref,
                'supplier_name': quotation.supplier.supplier.company_name if quotation.supplier else 'Supplier',
                'project_name': quotation.project.project_name,
                'call_offs': pending_call_offs,
                'company_name': company.company_name if company else 'Tresta'
            }
            
            html_content = render_to_string('emails/combined_call_off_email.html', context)
            
            email = EmailMessage(
                subject=f'New Combined Call Off Order for PO: {po_ref}',
                body=html_content,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[supplier_email],
            )
            email.content_subtype = 'html'
            email.attach(f'{po_ref}_Combined_CallOffs.pdf', pdf_bytes, 'application/pdf')
            try:
                email.send()
            except Exception as e:
                print(f"Error sending combined email: {e}")
        
        return Response({"detail": f"Approved {pending_call_offs.count()} call-offs successfully."}, status=status.HTTP_200_OK)
