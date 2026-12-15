from django.utils import timezone
from django.contrib.auth import authenticate
from rest_framework import status, permissions
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework_simplejwt.tokens import RefreshToken
from drf_spectacular.utils import extend_schema

from app.account.models import UserAccount, SupplierProfile, CompanySupplier
from .models import SupplierInvitation, SupplierInvoice
from .permissions import IsSupplier, IsActiveSupplierForCompany
from .serializers import (
    SupplierInvitationDetailSerializer,
    SupplierInvitationAcceptSerializer,
    SupplierCompanyRelationshipSerializer,
    SupplierCompanyUpdateSerializer,
    SupplierProfileSerializer,
    SupplierProfileUpdateSerializer,
    SupplierInvoiceSerializer,
    SupplierInvoiceCreateSerializer,
)


class SupplierInvitationDetailsView(APIView):
    permission_classes = [permissions.AllowAny]

    @extend_schema(responses={200: SupplierInvitationDetailSerializer})
    def get(self, request, token):
        try:
            invitation = SupplierInvitation.objects.select_related(
                "company", "company_supplier", "company_supplier__supplier"
            ).get(token=token)
        except SupplierInvitation.DoesNotExist:
            return Response(
                {"detail": "Invitation not found.", "code": "not_found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if invitation.is_expired() and invitation.status == SupplierInvitation.Status.PENDING:
            invitation.status = SupplierInvitation.Status.EXPIRED
            invitation.save(update_fields=["status"])

        serializer = SupplierInvitationDetailSerializer(invitation)
        return Response(serializer.data, status=status.HTTP_200_OK)


class SupplierInvitationAcceptView(APIView):
    permission_classes = [permissions.AllowAny]

    @extend_schema(request=SupplierInvitationAcceptSerializer, responses={200: dict})
    def post(self, request, token):
        try:
            invitation = SupplierInvitation.objects.select_related(
                "company", "company_supplier", "company_supplier__supplier"
            ).get(token=token)
        except SupplierInvitation.DoesNotExist:
            return Response(
                {"detail": "Invitation not found.", "code": "not_found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if invitation.status == SupplierInvitation.Status.ACCEPTED:
            return Response(
                {"detail": "This invitation has already been accepted.", "code": "already_accepted"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if invitation.status == SupplierInvitation.Status.DECLINED:
            return Response(
                {"detail": "This invitation was declined.", "code": "declined"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if invitation.is_expired():
            invitation.status = SupplierInvitation.Status.EXPIRED
            invitation.save(update_fields=["status"])
            return Response(
                {"detail": "This invitation has expired.", "code": "expired"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = SupplierInvitationAcceptSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        # Retrieve or create the user account
        user = UserAccount.objects.filter(email__iexact=invitation.email).first()
        is_new_user = not user or not user.has_usable_password()

        if is_new_user:
            password = serializer.validated_data.get("password")
            if not password or len(password) < 8:
                return Response(
                    {"password": ["Password must be at least 8 characters long."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if not user:
                user = UserAccount(
                    email=invitation.email.lower().strip(),
                    role=UserAccount.Role.SUPPLIER,
                )

            user.first_name = serializer.validated_data.get("first_name", user.first_name) or "Supplier"
            user.last_name = serializer.validated_data.get("last_name", user.last_name) or ""
            user.set_password(password)
            user.is_active = True
            user.role = UserAccount.Role.SUPPLIER
            user.save()
        else:
            # User already exists and has credentials
            user.is_active = True
            user.save(update_fields=["is_active"])

        # Ensure SupplierProfile exists
        company_name_input = serializer.validated_data.get("company_name") or invitation.supplier_name
        supplier_profile, _ = SupplierProfile.objects.get_or_create(
            user=user,
            defaults={"company_name": company_name_input or "Supplier"}
        )
        if company_name_input and not supplier_profile.company_name:
            supplier_profile.company_name = company_name_input
            supplier_profile.save(update_fields=["company_name"])

        # Create/ensure RoleAssignment for supplier
        from app.account.models import RoleAssignment
        RoleAssignment.objects.get_or_create(
            user=user,
            role=UserAccount.Role.SUPPLIER,
            company=invitation.company,
        )

        # Ensure CompanySupplier is linked and marked ACTIVE
        cs = invitation.company_supplier
        cs.supplier = supplier_profile
        cs.status = CompanySupplier.Status.ACTIVE
        cs.accepted_at = timezone.now()
        if serializer.validated_data.get("eom_payment_terms") is not None:
            cs.eom_payment_terms = serializer.validated_data["eom_payment_terms"]
        if serializer.validated_data.get("credit_limit") is not None:
            cs.credit_limit = serializer.validated_data["credit_limit"]
        cs.save()

        # Update Invitation
        invitation.status = SupplierInvitation.Status.ACCEPTED
        invitation.accepted_at = timezone.now()
        invitation.save()

        # Issue JWT tokens for instant seamless login
        refresh = RefreshToken.for_user(user)

        return Response({
            "success": True,
            "message": f"Invitation accepted! You are now connected to {invitation.company.company_name}.",
            "access_token": str(refresh.access_token),
            "refresh_token": str(refresh),
            "user": {
                "id": str(user.id),
                "email": user.email,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "role": user.role,
            },
            "company": {
                "id": str(invitation.company.id),
                "company_name": invitation.company.company_name,
            },
        }, status=status.HTTP_200_OK)


class SupplierInvitationDeclineView(APIView):
    permission_classes = [permissions.AllowAny]

    @extend_schema(responses={200: dict})
    def post(self, request, token):
        try:
            invitation = SupplierInvitation.objects.select_related("company_supplier").get(token=token)
        except SupplierInvitation.DoesNotExist:
            return Response(
                {"detail": "Invitation not found.", "code": "not_found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if invitation.status == SupplierInvitation.Status.ACCEPTED:
            return Response(
                {"detail": "This invitation has already been accepted.", "code": "already_accepted"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        invitation.status = SupplierInvitation.Status.DECLINED
        invitation.declined_at = timezone.now()
        invitation.save(update_fields=["status", "declined_at"])

        cs = invitation.company_supplier
        cs.status = CompanySupplier.Status.DECLINED
        cs.declined_at = timezone.now()
        cs.save(update_fields=["status", "declined_at"])

        return Response(
            {"success": True, "message": "You have declined this invitation."},
            status=status.HTTP_200_OK,
        )


class SupplierAuthLoginView(APIView):
    permission_classes = [permissions.AllowAny]

    @extend_schema(request=dict, responses={200: dict})
    def post(self, request):
        email = request.data.get("email", "").lower().strip()
        password = request.data.get("password", "")

        if not email or not password:
            return Response(
                {"detail": "Email and password are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = UserAccount.objects.filter(email=email).first()
        if not user or not user.check_password(password):
            return Response(
                {"detail": "Invalid email or password."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        if not user.is_active:
            return Response(
                {"detail": "Your account is inactive. Please contact support."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Verify supplier role
        if user.role != UserAccount.Role.SUPPLIER:
            from app.account.models import RoleAssignment
            has_supplier_profile = SupplierProfile.objects.filter(user=user).exists()
            has_supplier_role = RoleAssignment.objects.filter(user=user, role=UserAccount.Role.SUPPLIER).exists()
            if not has_supplier_profile and not has_supplier_role:
                return Response(
                    {"detail": "This login portal is reserved for suppliers."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        refresh = RefreshToken.for_user(user)

        # Get active company relationships
        active_relationships = CompanySupplier.objects.select_related("company").filter(
            supplier__user=user,
            status=CompanySupplier.Status.ACTIVE
        )
        companies_data = [
            {
                "id": str(rel.company.id),
                "company_name": rel.company.company_name,
                "credit_limit": str(rel.credit_limit),
                "eom_payment_terms": rel.eom_payment_terms,
            }
            for rel in active_relationships
        ]

        return Response({
            "access_token": str(refresh.access_token),
            "refresh_token": str(refresh),
            "user": {
                "id": str(user.id),
                "email": user.email,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "role": UserAccount.Role.SUPPLIER,
            },
            "active_companies": companies_data,
        }, status=status.HTTP_200_OK)


class SupplierCompanyListView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSupplier]

    @extend_schema(responses={200: SupplierCompanyRelationshipSerializer(many=True)})
    def get(self, request):
        relationships = CompanySupplier.objects.select_related("company", "supplier").filter(
            supplier__user=request.user
        ).order_by("-created_at")

        serializer = SupplierCompanyRelationshipSerializer(relationships, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class SupplierProfileView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSupplier]

    @extend_schema(responses={200: SupplierProfileSerializer})
    def get(self, request):
        profile, _ = SupplierProfile.objects.get_or_create(
            user=request.user,
            defaults={"company_name": request.user.first_name or request.user.email},
        )
        return Response(SupplierProfileSerializer(profile).data, status=status.HTTP_200_OK)

    @extend_schema(request=SupplierProfileUpdateSerializer, responses={200: SupplierProfileSerializer})
    def patch(self, request):
        profile, _ = SupplierProfile.objects.get_or_create(
            user=request.user,
            defaults={"company_name": request.user.first_name or request.user.email},
        )
        serializer = SupplierProfileUpdateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data
        if "company_name" in data and data["company_name"]:
            profile.company_name = data["company_name"]
        if "additional_emails" in data:
            primary = (request.user.email or "").lower().strip()
            cleaned = []
            seen = {primary}
            for email in data["additional_emails"]:
                e = str(email).lower().strip()
                if e and e not in seen:
                    seen.add(e)
                    cleaned.append(e)
            profile.additional_emails = cleaned
        if "sort_code" in data:
            profile.sort_code = data.get("sort_code") or ""
        if "account_number" in data:
            profile.account_number = data.get("account_number") or ""
        profile.save()
        return Response(SupplierProfileSerializer(profile).data, status=status.HTTP_200_OK)


class SupplierCompanyDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsSupplier]

    @extend_schema(request=SupplierCompanyUpdateSerializer, responses={200: SupplierCompanyRelationshipSerializer})
    def patch(self, request, pk):
        try:
            relationship = CompanySupplier.objects.select_related("company", "supplier").get(
                pk=pk, supplier__user=request.user
            )
        except CompanySupplier.DoesNotExist:
            return Response({"detail": "Company relationship not found."}, status=status.HTTP_404_NOT_FOUND)

        serializer = SupplierCompanyUpdateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        if "eom_payment_terms" in serializer.validated_data:
            relationship.eom_payment_terms = serializer.validated_data["eom_payment_terms"]
        if "credit_limit" in serializer.validated_data:
            relationship.credit_limit = serializer.validated_data["credit_limit"]
        relationship.save(update_fields=["eom_payment_terms", "credit_limit"])
        return Response(
            SupplierCompanyRelationshipSerializer(relationship).data,
            status=status.HTTP_200_OK,
        )


class SupplierInvoiceListView(APIView):
    permission_classes = [IsActiveSupplierForCompany]

    @extend_schema(responses={200: SupplierInvoiceSerializer(many=True)})
    def get(self, request):
        invoices = SupplierInvoice.objects.select_related(
            "company", "company_supplier", "company_supplier__supplier", "company_supplier__supplier__user"
        ).filter(
            company=request.active_company,
            company_supplier=request.active_company_supplier
        ).order_by("-created_at")

        serializer = SupplierInvoiceSerializer(invoices, many=True, context={"request": request})
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(request=SupplierInvoiceCreateSerializer, responses={201: SupplierInvoiceSerializer})
    def post(self, request):
        serializer = SupplierInvoiceCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        invoice = serializer.save(
            company=request.active_company,
            company_supplier=request.active_company_supplier,
            submitted_by=request.user,
            status=SupplierInvoice.Status.SUBMITTED
        )

        output_serializer = SupplierInvoiceSerializer(invoice, context={"request": request})
        return Response(output_serializer.data, status=status.HTTP_201_CREATED)


class SupplierInvoiceDetailView(APIView):
    permission_classes = [IsActiveSupplierForCompany]

    @extend_schema(responses={200: SupplierInvoiceSerializer})
    def get(self, request, pk):
        try:
            invoice = SupplierInvoice.objects.select_related(
                "company", "company_supplier", "company_supplier__supplier", "company_supplier__supplier__user"
            ).get(
                id=pk,
                company=request.active_company,
                company_supplier=request.active_company_supplier
            )
        except SupplierInvoice.DoesNotExist:
            return Response(
                {"detail": "Invoice not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = SupplierInvoiceSerializer(invoice, context={"request": request})
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(request=dict, responses={200: SupplierInvoiceSerializer})
    def patch(self, request, pk):
        try:
            invoice = SupplierInvoice.objects.select_related(
                "company", "company_supplier", "company_supplier__supplier", "company_supplier__supplier__user"
            ).get(
                id=pk,
                company=request.active_company,
                company_supplier=request.active_company_supplier
            )
        except SupplierInvoice.DoesNotExist:
            return Response({"detail": "Invoice not found."}, status=status.HTTP_404_NOT_FOUND)

        if "supplier_comments" in request.data:
            invoice.supplier_comments = request.data.get("supplier_comments") or ""
            invoice.save(update_fields=["supplier_comments"])

        serializer = SupplierInvoiceSerializer(invoice, context={"request": request})
        return Response(serializer.data, status=status.HTTP_200_OK)


class SupplierQuotationListView(APIView):
    permission_classes = [IsActiveSupplierForCompany]

    @extend_schema(responses={200: dict})
    def get(self, request):
        from app.procurement_department.models import Quotation
        from app.procurement_department.serializers import QuotationSerializer
        from django.db.models import Q

        quotations = Quotation.objects.select_related(
            "project", "supplier", "supplier__supplier", "main_folder", "sub_folder"
        ).prefetch_related(
            "line_items", "history"
        ).filter(
            Q(supplier=request.active_company_supplier) |
            (Q(project__company=request.active_company) & Q(supplier_email__icontains=request.user.email))
        ).distinct().order_by("-created_at")

        serializer = QuotationSerializer(quotations, many=True, context={"request": request})
        return Response(serializer.data, status=status.HTTP_200_OK)


class SupplierQuotationDetailView(APIView):
    permission_classes = [IsActiveSupplierForCompany]

    @extend_schema(responses={200: dict})
    def get(self, request, pk):
        from app.procurement_department.models import Quotation
        from app.procurement_department.serializers import QuotationSerializer
        from django.db.models import Q

        try:
            quotation = Quotation.objects.select_related(
                "project", "supplier", "supplier__supplier", "main_folder", "sub_folder"
            ).prefetch_related(
                "line_items", "history"
            ).get(
                Q(id=pk) & (
                    Q(supplier=request.active_company_supplier) |
                    (Q(project__company=request.active_company) & Q(supplier_email__icontains=request.user.email))
                )
            )
        except Quotation.DoesNotExist:
            return Response({"detail": "Quotation not found."}, status=status.HTTP_404_NOT_FOUND)

        serializer = QuotationSerializer(quotation, context={"request": request})
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(request=dict, responses={200: dict})
    def patch(self, request, pk):
        from app.procurement_department.models import Quotation
        from app.procurement_department.serializers import QuotationSerializer
        from app.procurement_department.quote_response import apply_supplier_quote_response
        from django.db.models import Q

        try:
            quotation = Quotation.objects.get(
                Q(id=pk) & (
                    Q(supplier=request.active_company_supplier) |
                    (Q(project__company=request.active_company) & Q(supplier_email__icontains=request.user.email))
                )
            )
        except Quotation.DoesNotExist:
            return Response({"detail": "Quotation not found."}, status=status.HTTP_404_NOT_FOUND)

        try:
            apply_supplier_quote_response(quotation, request)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        quotation.refresh_from_db()
        serializer = QuotationSerializer(quotation, context={"request": request})
        return Response(serializer.data, status=status.HTTP_200_OK)


class SupplierCallOffListView(APIView):
    """
    GET /supplier/call-offs/

    Returns all call-offs for this supplier grouped by PO (quote_ref).
    Used by the supplier portal to populate the PO -> Call-Off selector
    when submitting an invoice.
    """
    permission_classes = [IsActiveSupplierForCompany]

    @extend_schema(responses={200: dict})
    def get(self, request):
        from app.procurement_department.models import OrderLineCallOff
        from django.db.models import Q

        call_offs = OrderLineCallOff.objects.select_related(
            "line_item",
            "line_item__quotation",
            "line_item__quotation__project",
            "line_item__quotation__supplier",
        ).filter(
            Q(line_item__quotation__supplier=request.active_company_supplier) |
            (
                Q(line_item__quotation__project__company=request.active_company) &
                Q(line_item__quotation__supplier_email__icontains=request.user.email)
            )
        ).filter(approved_by__isnull=False).distinct().order_by("-date")

        grouped: dict = {}
        for co in call_offs:
            quotation = co.line_item.quotation
            po_ref = quotation.quote_ref
            if po_ref not in grouped:
                grouped[po_ref] = {
                    "po_ref": po_ref,
                    "quotation_id": str(quotation.id),
                    "project_name": quotation.project.project_name if quotation.project else "",
                    "call_offs": [],
                }
            try:
                total = float(co.price) * float(co.qty)
            except Exception:
                total = 0
            grouped[po_ref]["call_offs"].append({
                "id": str(co.id),
                "call_off_ref": co.call_off_ref,
                "price": str(co.price),
                "qty": str(co.qty),
                "total": f"{total:.2f}",
                "date": str(co.date),
                "expected_delivery_date": str(co.expected_delivery_date) if co.expected_delivery_date else None,
                "line_item_description": co.line_item.description,
            })

        return Response(list(grouped.values()), status=status.HTTP_200_OK)
