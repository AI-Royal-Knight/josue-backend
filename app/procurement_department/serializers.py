from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from app.account.models import CompanySupplier, SupplierProfile, UserAccount
from app.procurement_department.models import Quotation, QuotationLineItem, QuotationHistory, OrderLineCallOff
from app.project_admin.models import Project, ProjectFolder, ProjectSubfolder

class SupplierProfileSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(source='user.email', read_only=True)
    
    class Meta:
        model = SupplierProfile
        fields = ('id', 'company_name', 'email', 'additional_emails')

class CompanySupplierSerializer(serializers.ModelSerializer):
    supplier = SupplierProfileSerializer(read_only=True)
    invitation_token = serializers.SerializerMethodField()
    invitation_link = serializers.SerializerMethodField()
    
    class Meta:
        model = CompanySupplier
        fields = (
            'id', 'supplier', 'status', 'credit_limit', 'eom_payment_terms',
            'invited_at', 'accepted_at', 'declined_at',
            'invitation_token', 'invitation_link'
        )

    def get_invitation_token(self, obj):
        inv = obj.invitations.filter(status='pending').order_by('-created_at').first()
        return inv.token if inv else None

    def get_invitation_link(self, obj):
        token = self.get_invitation_token(obj)
        if not token:
            return None
        request = self.context.get('request')
        from core.utils import get_frontend_url
        frontend_url = get_frontend_url(request) if request else "https://tresta.cloud"
        return f"{frontend_url}/supplier/invitation/{token}"


class ProcurementSupplierInvoiceSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(source='company_supplier.supplier.company_name', read_only=True)
    supplier_email = serializers.CharField(source='company_supplier.supplier.user.email', read_only=True)
    file_url = serializers.SerializerMethodField()
    total_amount = serializers.SerializerMethodField()
    call_off_amount = serializers.SerializerMethodField()
    call_off_qty = serializers.SerializerMethodField()

    class Meta:
        from app.supplier.models import SupplierInvoice
        model = SupplierInvoice
        fields = (
            'id', 'invoice_number', 'invoice_date', 'amount', 'vat_amount', 'total_amount',
            'description', 'file', 'file_url', 'status', 'procurement_comments', 'supplier_comments',
            'supplier_name', 'supplier_email', 'created_at', 'processed_at',
            # PO / Call-off linkage fields
            'po_reference', 'call_off_reference', 'call_off_amount', 'call_off_qty',
        )
        read_only_fields = ('id', 'invoice_number', 'invoice_date', 'amount', 'description', 'file', 'created_at')

    def get_total_amount(self, obj):
        try:
            return str((obj.amount or 0) + (obj.vat_amount or 0))
        except Exception:
            return str(obj.amount or 0)

    def get_file_url(self, obj):
        if obj.file:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.file.url)
            return obj.file.url
        return None

    def get_call_off_amount(self, obj):
        """Total value of the linked call-off (price × qty)."""
        if obj.call_off:
            try:
                return str(obj.call_off.price * obj.call_off.qty)
            except Exception:
                pass
        return None

    def get_call_off_qty(self, obj):
        if obj.call_off:
            return str(obj.call_off.qty)
        return None

class InviteSupplierSerializer(serializers.Serializer):
    email = serializers.EmailField()
    company_name = serializers.CharField(max_length=255)

class QuotationLineItemSerializer(serializers.ModelSerializer):
    supplier_attachment_url = serializers.SerializerMethodField()
    procurement_attachment_url = serializers.SerializerMethodField()

    class Meta:
        model = QuotationLineItem
        fields = (
            'id', 'description', 'qty', 'discount', 'per', 'each', 'comments',
            'supplier_price', 'supplier_comment', 'supplier_attachment', 'supplier_attachment_url',
            'procurement_attachment', 'procurement_attachment_url',
        )

    def get_supplier_attachment_url(self, obj):
        if obj.supplier_attachment:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.supplier_attachment.url)
            return obj.supplier_attachment.url
        return None

    def get_procurement_attachment_url(self, obj):
        if obj.procurement_attachment:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.procurement_attachment.url)
            return obj.procurement_attachment.url
        return None

class QuotationHistorySerializer(serializers.ModelSerializer):
    class Meta:
        model = QuotationHistory
        fields = ('id', 'message', 'previous_total', 'previous_pdf', 'previous_line_items', 'date_recorded')

class OrderLineCallOffSerializer(serializers.ModelSerializer):
    call_off_by_name = serializers.CharField(source='called_off_by.full_name', read_only=True)
    approve_by_name = serializers.CharField(source='approved_by.full_name', read_only=True)

    class Meta:
        model = OrderLineCallOff
        fields = '__all__'
        read_only_fields = ('call_off_ref',)

class CallOffLineItemSerializer(serializers.ModelSerializer):
    history = OrderLineCallOffSerializer(source='call_offs', many=True, read_only=True)
    qty_remaining = serializers.SerializerMethodField()
    po_ref = serializers.CharField(source='quotation.quote_ref', read_only=True)
    project_name = serializers.CharField(source='quotation.project.project_name', read_only=True)
    main_folder_name = serializers.CharField(source='quotation.main_folder.name', read_only=True)
    sub_folder_name = serializers.CharField(source='quotation.sub_folder.name', read_only=True)
    variation_ref = serializers.CharField(source='quotation.variation_ref', read_only=True)
    supplier_name = serializers.SerializerMethodField()
    supplier_email = serializers.CharField(source='quotation.supplier_email', read_only=True)

    class Meta:
        model = QuotationLineItem
        fields = (
            'id', 'description', 'qty', 'per', 'each', 
            'po_ref', 'project_name', 'main_folder_name', 'sub_folder_name',
            'variation_ref', 'supplier_name', 'supplier_email',
            'management_approved', 'management_approved_date',
            'qty_remaining', 'history'
        )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_supplier_name(self, obj):
        q = obj.quotation
        if q:
            if q.supplier and q.supplier.supplier:
                return q.supplier.supplier.company_name
            return q.supplier_name or q.supplier_email or "Supplier"
        return "Supplier"

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_qty_remaining(self, obj):
        called_off_qty = sum(c.qty for c in obj.call_offs.all())
        return obj.qty - called_off_qty


class QuotationSerializer(serializers.ModelSerializer):
    supplier = serializers.PrimaryKeyRelatedField(queryset=CompanySupplier.objects.all(), required=False, allow_null=True)
    supplier_name = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    date_of_quote = serializers.DateField(required=False, default=timezone.localdate)
    line_items = QuotationLineItemSerializer(many=True, required=False)
    history = QuotationHistorySerializer(many=True, read_only=True)
    project_name = serializers.CharField(source='project.project_name', read_only=True)
    main_folder_name = serializers.CharField(source='main_folder.name', read_only=True)
    sub_folder_name = serializers.CharField(source='sub_folder.name', read_only=True)
    
    class Meta:
        model = Quotation
        fields = '__all__'
        read_only_fields = ('quote_ref',)

    def create(self, validated_data):
        line_items_data = validated_data.pop('line_items', [])
        line_files = self.context.get('line_files', {}) or {}
        if validated_data.get('po_created') and not validated_data.get('date_po_created'):
            validated_data['date_po_created'] = timezone.localdate()
        quotation = Quotation.objects.create(**validated_data)
        for idx, item_data in enumerate(line_items_data):
            attachment = line_files.get(idx)
            if attachment is not None:
                item_data['procurement_attachment'] = attachment
            QuotationLineItem.objects.create(quotation=quotation, **item_data)
        return quotation

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        # Currency and requesting company help the supplier UI render the right symbol/header
        ret['project_currency'] = getattr(instance.project, 'currency', None) or 'GBP'
        try:
            ret['requesting_company_name'] = instance.project.company.company_name
        except Exception:
            ret['requesting_company_name'] = ''
        # Fallback to the supplier's registered account email if none was provided
        if not ret.get('supplier_email') and instance.supplier and instance.supplier.supplier:
            try:
                ret['supplier_email'] = instance.supplier.supplier.user.email
            except AttributeError:
                pass
        # Determine supplier_name to display
        if instance.supplier and instance.supplier.supplier and instance.supplier.supplier.company_name:
            ret['supplier_name'] = instance.supplier.supplier.company_name
        elif not ret.get('supplier_name'):
            if instance.supplier_email:
                ret['supplier_name'] = instance.supplier_email.split(',')[0].strip()
            else:
                ret['supplier_name'] = "Unregistered Supplier"
        return ret

# Nested Serializers for Project -> Folders -> Subfolders
class ProjectSubfolderNestedSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProjectSubfolder
        fields = ('id', 'name')

class ProjectFolderNestedSerializer(serializers.ModelSerializer):
    subfolders = ProjectSubfolderNestedSerializer(many=True, read_only=True)
    
    class Meta:
        model = ProjectFolder
        fields = ('id', 'name', 'subfolders')

class ProjectNestedSerializer(serializers.ModelSerializer):
    folders = ProjectFolderNestedSerializer(many=True, read_only=True)
    
    class Meta:
        model = Project
        fields = ('id', 'project_name', 'folders')
