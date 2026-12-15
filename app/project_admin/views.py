from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status, permissions
from rest_framework.permissions import IsAuthenticated
from django.db import transaction

from drf_spectacular.utils import extend_schema

from app.account.permissions import (
    IsAdmin, 
    IsAdminOrProjectAdmin, 
    CanManageProjectFolders, 
    CanManageProjectRoles, 
    IsAdminOrProjectAdminOrCompanyManager
)
from .models import Project
from .serializers import (
    ProjectListSerializer,
    ProjectCreateSerializer,
    ProjectUpdateSerializer,
)

from django.db.models import Sum, Q
from datetime import date
from dateutil.relativedelta import relativedelta
import calendar

from app.procurement_department.models import PurchaseOrder, POCallOff
from app.commercial_department.models import Variation
from app.finance_department.models import ProformaNR
from .models import (
    LabourBooking,
    PlantHireBooking,
    LoadingClearingBooking,
    ManagementPrelimBooking,
    ProjectValueBooking
)


class MyProjectsView(APIView):
    """Returns projects visible to the currently authenticated user.
    - admin / project_admin  → all projects belonging to their company
    - all other roles        → only the projects they are directly assigned to
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: dict})
    def get(self, request):
        user = request.user
        if user.role in ["admin", "project_admin"]:
            if not user.company:
                return Response({"projects": [], "total_count": 0}, status=status.HTTP_200_OK)
            projects = Project.objects.filter(company=user.company)
        else:
            projects = user.accessible_projects

        serializer = ProjectListSerializer(projects, many=True)
        return Response(
            {"projects": serializer.data, "total_count": projects.count()},
            status=status.HTTP_200_OK,
        )


class ProjectListCreateView(APIView):
    permission_classes = [IsAdminOrProjectAdmin]

    @extend_schema(responses={200: ProjectListSerializer(many=True)})
    def get(self, request):
        if not request.user.company:
            return Response(
                {"error": "Admin has no associated company."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        projects = Project.objects.filter(company=request.user.company)

        serializer = ProjectListSerializer(projects, many=True)
        return Response(
            {
                "projects": serializer.data,
                "total_count": projects.count(),
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        request=ProjectCreateSerializer,
        responses={201: ProjectListSerializer},
    )
    def post(self, request):
        if not request.user.company:
            return Response(
                {"error": "Admin has no associated company."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = ProjectCreateSerializer(data=request.data)
        if serializer.is_valid():
            project = serializer.save(company=request.user.company)
            
            # Automatically assign the creator to the project as a Project Admin
            from app.account.models import RoleAssignment, UserAccount
            
            RoleAssignment.objects.create(
                user=request.user,
                role=UserAccount.Role.PROJECT_ADMIN,
                project=project,
                company=request.user.company
            )
            request.user.assigned_projects.add(project)

            return Response(
                ProjectListSerializer(project).data,
                status=status.HTTP_201_CREATED,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ProjectFinancialBreakdownView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: dict})
    def get(self, request, pk):
        try:
            project = Project.objects.get(pk=pk)
        except Project.DoesNotExist:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        if request.user.role != "super_admin" and not request.user.is_superuser:
            if not request.user.company or project.company_id != request.user.company_id:
                return Response({"error": "You do not have access to this project."}, status=status.HTTP_403_FORBIDDEN)

        start_date = project.start_date or project.created_at.date()
        today = date.today()
        
        app_date = project.monthly_application_date or 15
        
        # Start from the first application period
        current_start = start_date
        if current_start.day >= app_date:
            current_start = current_start.replace(day=app_date)
        else:
            current_start = (current_start - relativedelta(months=1)).replace(day=app_date)
            
        breakdown_data = []
        
        while current_start <= today:
            current_end = current_start + relativedelta(months=1) - relativedelta(days=1)
            
            # Period String — includes year so each month row is unique
            month_name_start = calendar.month_name[current_start.month]
            month_name_end = calendar.month_name[current_end.month]
            period_str = f"{current_start.day} {month_name_start[:3]} {current_start.year} – {current_end.day} {month_name_end[:3]} {current_end.year}"

            # Queries
            # Variations
            from django.db.models import F, Sum, ExpressionWrapper, DecimalField
            from app.commercial_department.models import Variation

            variations = Variation.objects.filter(
                project=project, 
                date__lte=current_end, 
                date__gte=current_start
            )
            var_agg = variations.aggregate(
                val=Sum(
                    ExpressionWrapper(
                        (F('lines__labour') + F('lines__material')) * F('lines__qty'),
                        output_field=DecimalField()
                    )
                ),
                lab_val=Sum(
                    ExpressionWrapper(
                        F('lines__labour') * F('lines__qty'),
                        output_field=DecimalField()
                    )
                ),
                mat=Sum('lines__material')
            )
            var_val = var_agg['val'] or 0
            var_lab_val = var_agg['lab_val'] or 0
            var_mat = var_agg['mat'] or 0

            from app.project_admin.models import UserInvoice
            signed_off_filter = (
                Q(supervisor_approved=True) |
                Q(manager_approved=True) |
                Q(contracts_manager_approved=True) |
                Q(project_director_approved=True) |
                Q(managing_director_approved=True)
            )
            var_invoices = UserInvoice.objects.filter(
                project=project,
                source_type=UserInvoice.SourceType.VARIATION,
                status=UserInvoice.Status.SUBMITTED,
                date__lte=current_end,
                date__gte=current_start
            ).filter(signed_off_filter)
            var_ids = [str(vid) for vid in var_invoices.values_list('source_id', flat=True) if vid]
            if var_ids:
                var_lab_agg = Variation.objects.filter(id__in=var_ids).aggregate(lab=Sum('lines__labour_target'))
                var_lab = var_lab_agg['lab'] or 0
            else:
                var_lab = 0
            var_claim = 0
            for vid in set(var_ids):
                v = Variation.objects.filter(id=vid).first()
                if not v:
                    continue
                v_lab_target = v.lines.aggregate(t=Sum('labour_target'))['t'] or 0
                if v_lab_target <= 0:
                    continue
                    
                v_total_agg = v.lines.aggregate(
                    t=Sum(
                        ExpressionWrapper(
                            (F('labour') + F('material')) * F('qty'),
                            output_field=DecimalField()
                        )
                    )
                )
                v_total = v_total_agg['t'] or 0
                
                user_claim = var_invoices.filter(source_id=str(vid)).aggregate(t=Sum('total'))['t'] or 0
                
                percentage = min(float(user_claim) / float(v_lab_target), 1.0)
                var_claim += float(v_total) * percentage
            
            # PO Call Offs
            pos = PurchaseOrder.objects.filter(project=project)
            call_offs = POCallOff.objects.filter(po__in=pos, date__lte=current_end, date__gte=current_start, is_approved=True)
            po_called_off = call_offs.aggregate(total=Sum('amount'))['total'] or 0
            
            # Proforma NR
            from app.project_admin.models import UserInvoice
            proformas = UserInvoice.objects.filter(
                project=project, 
                source_type=UserInvoice.SourceType.PROFORMA,
                status=UserInvoice.Status.SUBMITTED,
                date__lte=current_end, 
                date__gte=current_start
            )
            prof_nr = proformas.aggregate(amt=Sum('total'))['amt'] or 0
            prof_nr_mat = 0 # No material estimate on UserInvoice
            
            # Bookings
            plant_hire = PlantHireBooking.objects.filter(project=project, date__lte=current_end, date__gte=current_start, is_approved=True).aggregate(t=Sum('amount'))['t'] or 0
            loading_clearing = LoadingClearingBooking.objects.filter(project=project, date__lte=current_end, date__gte=current_start, is_approved=True).aggregate(t=Sum('amount'))['t'] or 0
            management_prelims = ManagementPrelimBooking.objects.filter(project=project, date__lte=current_end, date__gte=current_start, is_approved=True).aggregate(t=Sum('amount'))['t'] or 0
            
            # Labour target expenditure booked off and signed off by mobile app users
            lt_invoices = UserInvoice.objects.filter(
                project=project,
                source_type=UserInvoice.SourceType.LABOUR_TARGET,
                status=UserInvoice.Status.SUBMITTED,
                date__lte=current_end,
                date__gte=current_start
            ).filter(signed_off_filter)
            labour_target = float(lt_invoices.aggregate(t=Sum('total'))['t'] or 0.0)

            # Calculate project value booked via labour target connection
            from app.project_admin.models import FolderAssignment
            period_assignments = FolderAssignment.objects.filter(
                subfolder__folder__project=project
            ).select_related('subfolder')
            assignment_map = {str(a.id): a.subfolder for a in period_assignments}

            booked_project_value = 0.0
            for inv in lt_invoices:
                sid = inv.source_id or ""
                parts = sid.split(":")
                aid = parts[0]
                subfolder = assignment_map.get(aid)
                if not subfolder:
                    continue
                rows = subfolder.rows or []
                if len(parts) == 2:
                    try:
                        row_idx = int(parts[1])
                        if 0 <= row_idx < len(rows):
                            row = rows[row_idx]
                            row_pv = float(row.get('projectValue', 0) or 0)
                            row_lt = float(row.get('labourTarget', 0) or 0)
                            inv_amt = float(inv.total or 0)
                            if row_lt > 0:
                                booked_project_value += min(inv_amt / row_lt, 1.0) * row_pv
                            else:
                                booked_project_value += inv_amt
                    except (ValueError, TypeError):
                        pass
                else:
                    sub_pv = float(subfolder.project_value or 0)
                    sub_lt = float(subfolder.labour_target or 0) if hasattr(subfolder, 'labour_target') else 0
                    inv_amt = float(inv.total or 0)
                    if sub_lt > 0:
                        booked_project_value += min(inv_amt / sub_lt, 1.0) * sub_pv
                    else:
                        booked_project_value += inv_amt

            application_value = booked_project_value + var_claim
            project_value = application_value
            
            # Unclaimed Logic and Overspend — both share the same two inputs:
            #   labour_target = SUM(subfolder row labourTarget values)
            #   user_invoices = SUM(SUBMITTED LABOUR_TARGET UserInvoices)
            # Unclaimed  = MAX(labour_target - invoices, 0)
            # Overspend  = MAX(invoices - labour_target, 0)
            # Both are mutually exclusive — only one can be > 0 at a time.
            from app.project_admin.models import FolderAssignment
            period_assignments = FolderAssignment.objects.filter(
                subfolder__folder__project=project
            ).select_related('subfolder')
            subfolder_map = {}
            for a in period_assignments:
                sub_id = a.subfolder.id
                if sub_id not in subfolder_map:
                    subfolder_map[sub_id] = {
                        'subfolder': a.subfolder,
                        'assignment_ids': []
                    }
                subfolder_map[sub_id]['assignment_ids'].append(str(a.id))

            period_unclaimed = 0.0
            period_overspend = 0.0

            for data in subfolder_map.values():
                sub = data['subfolder']
                assignment_ids = data['assignment_ids']
                rows = sub.rows or []

                

                # Per-row comparison: each row has its own labour target and its own invoice
                for row_index, row in enumerate(rows):
                    row_lt = float(row.get('labourTarget', 0) or 0)
                    if row_lt == 0:
                        # If row has no target, skip (nothing to compare)
                        continue

                    # Find invoices submitted for this specific row (source_id = "aid:row_index")
                    q_row = Q()
                    for aid in assignment_ids:
                        q_row |= Q(source_id=f"{aid}:{row_index}")

                    row_invoiced = UserInvoice.objects.filter(
                        q_row,
                        project=project,
                        source_type=UserInvoice.SourceType.LABOUR_TARGET,
                        date__lte=current_end,
                        date__gte=current_start,
                    ).aggregate(t=Sum('total'))['t'] or 0
                    row_invoiced = float(row_invoiced)

                    period_unclaimed += max(row_lt - row_invoiced, 0.0)
                    period_overspend += max(row_invoiced - row_lt, 0.0)

                # Also handle subfolders with no rows but a top-level labour_target
                if not rows and sub.labour_target:
                    sub_lt = float(sub.labour_target)
                    q_sub = Q()
                    for aid in assignment_ids:
                        q_sub |= Q(source_id=aid) | Q(source_id__startswith=f"{aid}:")
                    sub_invoiced = float(UserInvoice.objects.filter(
                        q_sub,
                        project=project,
                        source_type=UserInvoice.SourceType.LABOUR_TARGET,
                        date__lte=current_end,
                        date__gte=current_start,
                    ).aggregate(t=Sum('total'))['t'] or 0)
                    period_unclaimed += max(sub_lt - sub_invoiced, 0.0)
                    period_overspend += max(sub_invoiced - sub_lt, 0.0)

            unclaimed = period_unclaimed
            overspend = period_overspend

            money_on_hold = 0  # no retainage module yet
            
            from app.procurement_department.models import Quotation
            var_pos = Quotation.objects.filter(
                project=project,
                status=Quotation.Status.APPROVED,
                date_of_quote__lte=current_end,
                date_of_quote__gte=current_start
            ).exclude(
                Q(variation_ref__isnull=True) | 
                Q(variation_ref__exact="") | 
                Q(variation_ref__iexact="none") | 
                Q(variation_ref__exact="-")
            )
            var_po_raised = var_pos.aggregate(total=Sum('quote_total'))['total'] or 0

            breakdown_data.append({
                "period": period_str,
                "currency": project.currency or "GBP",
                "applicationValue": float(application_value),
                "projectValue": float(project_value),
                "labourTarget": float(labour_target),
                "overspend": float(overspend),
                "unclaimed": float(unclaimed),
                "moneyOnHold": float(money_on_hold),
                "poCalledOff": float(po_called_off),
                "loadingAndClearing": float(loading_clearing),
                "managementPrelims": float(management_prelims),
                "plantHire": float(plant_hire),
                "proformaNR": float(prof_nr),
                "proformaNRMaterialEstimate": float(prof_nr_mat),
                "variationValue": float(var_val),
                "variationLabourValue": float(var_lab_val),
                "variationLabourTarget": float(var_lab),
                "variationPoCalledOff": float(var_po_raised),
                "variationClaimed": float(var_claim),
            })
            
            current_start += relativedelta(months=1)
        # Total PO Raised Logic
        from app.procurement_department.models import Quotation
        
        
        # Every approved Purchase Order contributes (normal POs only, no variation ref)
        approved_pos = Quotation.objects.filter(
            project=project,
            status=Quotation.Status.APPROVED,
        ).filter(
            Q(variation_ref__isnull=True) | 
            Q(variation_ref__exact="") | 
            Q(variation_ref__iexact="none") | 
            Q(variation_ref__exact="-")
        )
        total_po_raised = approved_pos.aggregate(total=Sum('quote_total'))['total'] or 0

        return Response({
            "breakdown": breakdown_data,
            "total_po_raised": float(total_po_raised)
        }, status=status.HTTP_200_OK)


class ProjectDetailView(APIView):
    permission_classes = [IsAdminOrProjectAdmin]

    def get_object(self, pk, company):
        try:
            return Project.objects.get(pk=pk, company=company)
        except Project.DoesNotExist:
            return None

    @extend_schema(responses={200: ProjectListSerializer})
    def get(self, request, pk):
        if not request.user.company:
            return Response(
                {"error": "Admin has no associated company."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        project = self.get_object(pk, request.user.company)
        if not project:
            return Response(
                {"error": "Project not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = ProjectListSerializer(project)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        request=ProjectUpdateSerializer,
        responses={200: ProjectListSerializer},
    )
    def put(self, request, pk):
        if not request.user.company:
            return Response(
                {"error": "Admin has no associated company."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        project = self.get_object(pk, request.user.company)
        if not project:
            return Response(
                {"error": "Project not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = ProjectUpdateSerializer(project, data=request.data, partial=True)
        if serializer.is_valid():
            project = serializer.save()
            return Response(
                ProjectListSerializer(project).data,
                status=status.HTTP_200_OK,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(responses={200: dict})
    def delete(self, request, pk):
        if not request.user.company:
            return Response(
                {"error": "Admin has no associated company."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        project = self.get_object(pk, request.user.company)
        if not project:
            return Response(
                {"error": "Project not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        project.delete()
        return Response(
            {"message": "Project deleted successfully."},
            status=status.HTTP_204_NO_CONTENT,
        )

class CompanyUsersView(APIView):
    permission_classes = [IsAdminOrProjectAdminOrCompanyManager]

    @extend_schema(responses={200: dict})
    def get(self, request):
        if not request.user.company:
            return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)
        
        from app.account.models import UserAccount
        
        
        company = request.user.company
        company_query = Q(company=company)
        
        if company.company_name:
            company_query |= Q(company__company_name__iexact=company.company_name)
        if company.company_number:
            company_query |= Q(company__company_number=company.company_number)
            
        users = UserAccount.objects.filter(company_query).exclude(
            role__in=[
                UserAccount.Role.SUPER_ADMIN, 
                UserAccount.Role.ADMIN,
                UserAccount.Role.PROJECT_ADMIN,
                UserAccount.Role.MANAGING_DIRECTOR
            ]
        ).distinct()
        role_param = request.query_params.get("role")
        if role_param:
            users = users.filter(role=role_param)

        approved_only = request.query_params.get("approved_only")
        if approved_only and approved_only.lower() in ["true", "1", "yes"]:
            users = users.filter(profile__is_approved=True)

        users_data = []
        for user in users:
            name = user.full_name
            if not name:
                name = user.email.split('@')[0]
            profile = getattr(user, 'profile', None)
            users_data.append({
                "id": str(user.id),
                "name": name,
                "email": user.email,
                "role": user.role,
                "approvedUser": profile.is_approved if profile else False,
                "approvedByRole": profile.approved_by.role if profile and profile.approved_by else None,
                "approvedBy": dict(UserAccount.Role.choices).get(profile.approved_by.role, profile.approved_by.role) if profile and profile.approved_by else "",
            })
            
        print(f"CompanyUsersView(role={role_param}, company={request.user.company}) returned {len(users_data)} users.")
        return Response({"users": users_data}, status=status.HTTP_200_OK)


class ProjectRoleAssignmentsView(APIView):
    permission_classes = [CanManageProjectRoles]

    @extend_schema(responses={200: dict})
    def get(self, request, pk):
        if not request.user.company:
            return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            project = Project.objects.get(pk=pk, company=request.user.company)
        except Project.DoesNotExist:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        # Get all role assignments for this project
        from app.account.models import RoleAssignment, UserAccount
        from .serializers import RoleAssignmentSerializer

        assignments = RoleAssignment.objects.filter(project=project)
        
        # Group by role
        roles_data = []
        for role_key, role_name in UserAccount.Role.choices:
            if role_key in [UserAccount.Role.SUPER_ADMIN, UserAccount.Role.ADMIN, UserAccount.Role.MANAGING_DIRECTOR]:
                continue # Skip system and company-level executive roles
                
            role_assignments = assignments.filter(role=role_key)
            users_data = []
            seen_users = set()
            for assignment in role_assignments:
                if assignment.user and assignment.user.id not in seen_users:
                    seen_users.add(assignment.user.id)
                    name = assignment.user.full_name
                    if not name:
                        name = assignment.user.email.split('@')[0]
                    users_data.append({
                        "id": str(assignment.user.id),
                        "name": name,
                        "checked": True
                    })
                    
            roles_data.append({
                "role": role_name,
                "role_key": role_key,
                "users": users_data
            })

        return Response(roles_data, status=status.HTTP_200_OK)

    @extend_schema(request=dict, responses={200: dict})
    def post(self, request, pk):
        if not request.user.company:
            return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            project = Project.objects.get(pk=pk, company=request.user.company)
        except Project.DoesNotExist:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        role_key = request.data.get("role_key")
        user_ids = request.data.get("user_ids", [])

        if not role_key:
            return Response({"error": "role_key is required."}, status=status.HTTP_400_BAD_REQUEST)

        from app.account.models import RoleAssignment, UserAccount

        if role_key in [
            UserAccount.Role.SUPER_ADMIN,
            UserAccount.Role.ADMIN,
            UserAccount.Role.MANAGING_DIRECTOR,
            UserAccount.Role.PROJECT_ADMIN,
        ]:
            return Response(
                {"error": "This role cannot be assigned from project management."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        
        # Verify users exist and are in the company (using the same logic as GET)
        company = request.user.company
        company_query = Q(company=company)
        
        if company.company_name:
            company_query |= Q(company__company_name__iexact=company.company_name)
        if company.company_number:
            company_query |= Q(company__company_number=company.company_number)

        users = UserAccount.objects.filter(company_query, id__in=user_ids).distinct()
        
        try:
            # Get existing assignments for this role
            old_assignments = RoleAssignment.objects.filter(role=role_key, project=project)
            old_user_ids = list(old_assignments.values_list('user_id', flat=True))

            # Validation: Admin, Super Admin, Project Admin, and Managing Director are mutually exclusive with all other project roles
            top_roles = ["project_admin", "admin", "super_admin", "managing_director"]
            
            # Check newly assigned users
            new_users = users.exclude(id__in=old_user_ids)
            for user in new_users:
                if user.role in ["admin", "super_admin", "managing_director"]:
                    return Response(
                        {"error": f"User {user.email} is a {user.role.replace('_', ' ').title()} and cannot be assigned to project roles."},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                
                existing_roles = RoleAssignment.objects.filter(user=user, project=project).exclude(role=role_key).values_list('role', flat=True)
                
                if role_key in top_roles:
                    if existing_roles.exists():
                        return Response(
                            {"error": f"User {user.email} is already assigned to another role in this project and cannot be a {role_key.replace('_', ' ').title()}."}, 
                            status=status.HTTP_400_BAD_REQUEST
                        )
                else:
                    if "project_admin" in existing_roles or user.role == "project_admin":
                        return Response(
                            {"error": f"User {user.email} is a Project Admin and cannot be assigned to another role."}, 
                            status=status.HTTP_400_BAD_REQUEST
                        )
                    if "managing_director" in existing_roles or user.role == "managing_director":
                        return Response(
                            {"error": f"User {user.email} is a Managing Director and cannot be assigned to another role."}, 
                            status=status.HTTP_400_BAD_REQUEST
                        )

            # Delete existing assignments for this role and project
            old_assignments.delete()
            
            # Create new assignments
            for user in users:
                RoleAssignment.objects.create(
                    user=user,
                    role=role_key,
                    project=project,
                    company=request.user.company
                )
                # Add project to user's assigned projects list so they can see it
                if not user.accessible_projects.filter(id=project.id).exists():
                    user.assigned_projects.add(project)
                    # Create a notification for the user
                    from app.account.models import Notification
                    Notification.objects.create(
                        user=user,
                        title="Project Assigned",
                        body=f"You have been assigned to {project.project_name} as {role_key}.",
                        type=Notification.Type.PROJECT_ASSIGNED
                    )
            
            # For any user removed from this role, if they have no other roles in the project,
            # remove the project from their assigned_projects
            for uid in old_user_ids:
                if uid not in [u.id for u in users]:
                    still_assigned = RoleAssignment.objects.filter(user_id=uid, project=project).exists()
                    if not still_assigned:
                        try:
                            u = UserAccount.objects.get(id=uid)
                            u.assigned_projects.remove(project)
                        except UserAccount.DoesNotExist:
                            pass
            
            return Response({"message": "Role assignments updated successfully."}, status=status.HTTP_200_OK)
        except Exception as e:
            import traceback
            error_msg = f"Exception in post: {str(e)}\n{traceback.format_exc()}"
            print(error_msg)
            with open("/tmp/django_500_error.log", "w") as f:
                f.write(error_msg)
            return Response({"error": error_msg}, status=status.HTTP_400_BAD_REQUEST)


from .models import ProjectFolder, ProjectSubfolder
from .serializers import ProjectFolderSerializer

class ProjectFoldersView(APIView):
    permission_classes = [CanManageProjectFolders]

    @extend_schema(responses={200: dict})
    def get(self, request, pk):
        if not request.user.company:
            return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            project = Project.objects.get(pk=pk, company=request.user.company)
        except Project.DoesNotExist:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        folders = ProjectFolder.objects.filter(project=project)
        serializer = ProjectFolderSerializer(folders, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(request=dict, responses={200: dict})
    def post(self, request, pk):
        if not request.user.company:
            return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            project = Project.objects.get(pk=pk, company=request.user.company)
        except Project.DoesNotExist:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
            
        # payload format: {"name": "Electrical", "is_management": False, "subfolders": [{"name": "Wiring", "project_value": 1000, "labour_target": 200}]}
        name = request.data.get("name")
        is_management = request.data.get("is_management", False)
        subfolders = request.data.get("subfolders", [])

        if not name:
            return Response({"error": "Folder name is required."}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            folder = ProjectFolder.objects.create(
                project=project,
                name=name,
                is_management=is_management
            )
            for sub in subfolders:
                ProjectSubfolder.objects.create(
                    folder=folder,
                    name=sub.get("name", "Unnamed"),
                    project_value=sub.get("project_value", 0),
                    labour_target=sub.get("labour_target", 0)
                )

        # return full updated list
        folders = ProjectFolder.objects.filter(project=project)
        serializer = ProjectFolderSerializer(folders, many=True)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class ProjectFoldersBulkUpdateView(APIView):
    permission_classes = [CanManageProjectFolders]

    @extend_schema(request=dict, responses={200: dict})
    def put(self, request, pk):
        if not request.user.company:
            return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            project = Project.objects.get(pk=pk, company=request.user.company)
        except Project.DoesNotExist:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        # payload format: [{"id": "...", "name": "...", "subfolders": [{"id": "...", "name": "...", "rows": []}]}]
        folders_data = request.data
        if not isinstance(folders_data, list):
            return Response({"error": "Expected a list of folders."}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            import uuid
            def is_valid_uuid(val):
                try:
                    uuid.UUID(str(val))
                    return True
                except ValueError:
                    return False

            # Delete existing folders not in payload (only filter valid UUIDs)
            folder_ids = [f.get("id") for f in folders_data if f.get("id") and is_valid_uuid(f.get("id"))]
            ProjectFolder.objects.filter(project=project).exclude(id__in=folder_ids).delete()
            
            for f_data in folders_data:
                f_id = f_data.get("id")
                f_name = f_data.get("name")
                
                folder = None
                if f_id and is_valid_uuid(f_id):
                    folder = ProjectFolder.objects.filter(id=f_id, project=project).first()
                
                if folder:
                    folder.name = f_name
                    folder.is_management = f_data.get("is_management", False)
                    folder.save()
                else:
                    folder = ProjectFolder.objects.create(project=project, name=f_name, is_management=f_data.get("is_management", False))
                        
                subfolders_data = f_data.get("subfolders", [])
                sub_ids = [s.get("id") for s in subfolders_data if s.get("id") and is_valid_uuid(s.get("id"))]
                ProjectSubfolder.objects.filter(folder=folder).exclude(id__in=sub_ids).delete()
                
                for s_data in subfolders_data:
                    s_id = s_data.get("id")
                    s_name = s_data.get("name")
                    s_rows = s_data.get("rows", [])
                    s_pv = s_data.get("project_value", 0)
                    s_lt = s_data.get("labour_target", 0)
                    
                    sub = None
                    if s_id and is_valid_uuid(s_id):
                        sub = ProjectSubfolder.objects.filter(id=s_id, folder=folder).first()

                    if sub:
                        sub.name = s_name
                        sub.rows = s_rows
                        sub.project_value = s_pv
                        sub.labour_target = s_lt
                        sub.save()
                    else:
                        sub = ProjectSubfolder.objects.create(
                            folder=folder, 
                            name=s_name, 
                            rows=s_rows,
                            project_value=s_pv,
                            labour_target=s_lt
                        )

                    if sub:
                        s_assignments = s_data.get("assignments", [])
                        # extract user_id from either direct 'user_id' key or nested 'user' dict
                        assign_user_ids = []
                        for a in s_assignments:
                            if a.get("user_id"):
                                assign_user_ids.append(a.get("user_id"))
                            elif a.get("user") and isinstance(a.get("user"), dict) and a["user"].get("id"):
                                assign_user_ids.append(a["user"]["id"])
                        
                        from .models import FolderAssignment
                        FolderAssignment.objects.filter(subfolder=sub).exclude(user_id__in=assign_user_ids).delete()
                        
                        from app.account.models import UserAccount
                        for a_data in s_assignments:
                            u_id = a_data.get("user_id")
                            if not u_id and a_data.get("user") and isinstance(a_data.get("user"), dict):
                                u_id = a_data["user"].get("id")
                            if not u_id:
                                continue
                            try:
                                user_obj = UserAccount.objects.get(id=u_id, company=request.user.company)
                                FolderAssignment.objects.update_or_create(
                                    subfolder=sub,
                                    user=user_obj,
                                    defaults={
                                        "hide_labour_target": a_data.get("hide_labour_target", False),
                                        "is_management_assignment": a_data.get("is_management_assignment", False)
                                    }
                                )
                                # Ensure user can see the project
                                user_obj.assigned_projects.add(project)
                                if user_obj.role == UserAccount.Role.EMPLOYEE:
                                    from app.account.models import RoleAssignment
                                    RoleAssignment.objects.get_or_create(
                                        user=user_obj,
                                        role=UserAccount.Role.EMPLOYEE,
                                        project=project,
                                        defaults={"company": project.company},
                                    )
                            except UserAccount.DoesNotExist:
                                pass

        # return full updated list
        folders = ProjectFolder.objects.filter(project=project)
        serializer = ProjectFolderSerializer(folders, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


from .models import ApprovalConfiguration
from .serializers import ApprovalConfigurationSerializer

class ProjectApprovalConfigurationsView(APIView):
    def get_permissions(self):
        if self.request.method == 'GET':
            return [IsAuthenticated()]
        return [IsAdminOrProjectAdmin()]

    @extend_schema(responses={200: dict})
    def get(self, request, pk):
        if not request.user.company:
            return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            project = Project.objects.get(pk=pk, company=request.user.company)
        except Project.DoesNotExist:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        configs = ApprovalConfiguration.objects.filter(project=project)
        serializer = ApprovalConfigurationSerializer(configs, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(request=dict, responses={200: dict})
    def put(self, request, pk):
        if not request.user.company:
            return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            project = Project.objects.get(pk=pk, company=request.user.company)
        except Project.DoesNotExist:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        # payload format: list of dicts with action_type, condition_value, required_roles
        configs_data = request.data
        if not isinstance(configs_data, list):
            return Response({"error": "Expected a list of approval configurations."}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            ApprovalConfiguration.objects.filter(project=project).delete()
            
            for c_data in configs_data:
                action_type = c_data.get("action_type")
                if not action_type:
                    continue
                ApprovalConfiguration.objects.create(
                    project=project,
                    action_type=action_type,
                    condition_value=c_data.get("condition_value", "ALL"),
                    required_roles=c_data.get("required_roles", ""),
                    role_thresholds=c_data.get("role_thresholds", {}),
                    toggle_states=c_data.get("toggle_states", []),
                    is_active=c_data.get("is_active", True)
                )

        configs = ApprovalConfiguration.objects.filter(project=project)
        serializer = ApprovalConfigurationSerializer(configs, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)



from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from app.employee.models import RFI, RFIMessage
from app.employee.serializers import DashboardRFISerializer, RFIMessageSerializer

def save_uploaded_document(file_obj, project_id, request=None, folder_name="rfis"):
    """
    Safely uploads a document. Saves directly to Django's default_storage.
    Handles up to 100MB files, preserves original filenames without random hashes,
    and returns URLs suitable for direct inline browser preview (PDF/image) and download.
    """
    if not file_obj:
        return None

    if hasattr(file_obj, 'seek'):
        file_obj.seek(0)

    filename = getattr(file_obj, 'name', 'document')
    from django.core.files.storage import default_storage
    import os
    import time

    clean_name = os.path.basename(filename)
    unique_name = f"{int(time.time())}_{clean_name}"
    saved_path = default_storage.save(f"{folder_name}/{project_id}/{unique_name}", file_obj)

    relative_url = default_storage.url(saved_path)
    if request:
        document_url = request.build_absolute_uri(relative_url)
    else:
        document_url = relative_url

    return document_url

class DashboardRFIListView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    @extend_schema(responses={200: dict})
    def get(self, request):
        user = request.user
        active_role = request.headers.get("X-Active-Role") or getattr(user, 'active_role', user.role)
        is_company_wide = (
            user.role in [
                "admin", "project_admin", "super_admin", "managing_director",
                "project_director", "technical_department"
            ] or
            active_role in [
                "admin", "project_admin", "super_admin", "managing_director",
                "project_director", "technical_department"
            ] or
            user.is_superuser or user.is_staff
        )

        if is_company_wide and user.company:
            rfis = RFI.objects.filter(project__company=user.company)
        else:
            rfis = RFI.objects.filter(project__in=user.accessible_projects)
            if user.company:
                rfis = rfis.filter(project__company=user.company)

        if user.role == "technical_department" or active_role == "technical_department":
            rfis = rfis.filter(assigned_to_technical_department=True)

        serializer = DashboardRFISerializer(rfis.order_by('-created_at'), many=True, context={'request': request})
        return Response({"rfis": serializer.data}, status=status.HTTP_200_OK)

    @extend_schema(request=dict, responses={200: dict})
    def post(self, request):
        user = request.user
        project_id = request.data.get('project_id')
        if not project_id:
            return Response({"error": "project_id is required"}, status=status.HTTP_400_BAD_REQUEST)
        
        from app.project_admin.models import Project
        try:
            project = Project.objects.get(id=project_id)
        except Project.DoesNotExist:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        if user.company and project.company_id != user.company_id and user.role != "super_admin" and not user.is_superuser:
            return Response({"error": "You do not have access to this project."}, status=status.HTTP_403_FORBIDDEN)

        active_role = request.headers.get("X-Active-Role") or getattr(user, 'active_role', user.role)
        allowed_roles = [
            "admin", "project_admin", "super_admin", "managing_director",
            "project_director", "contracts_manager", "manager", "managers",
            "supervisor", "technical_department", "commercial_department"
        ]
        is_allowed = (
            user.role in allowed_roles or
            active_role in allowed_roles or
            user.is_superuser or user.is_staff or
            user.role_assignments.filter(project=project).exists() or
            user.accessible_projects.filter(id=project.id).exists()
        )
        if not is_allowed:
            return Response({"error": "Unauthorized"}, status=status.HTTP_403_FORBIDDEN)
                
        description = request.data.get('description', '')
        trade = request.data.get('trade', 'General')
        
        uploaded_files = request.FILES.getlist('files')
        if not uploaded_files:
            uploaded_files = request.FILES.getlist('document') or request.FILES.getlist('attachment')
        if not uploaded_files:
            single = request.FILES.get('document') or request.FILES.get('attachment') or request.FILES.get('file')
            if single:
                uploaded_files = [single]

        uploaded_urls = []
        for f in uploaded_files:
            url = save_uploaded_document(f, project.id, request, folder_name="rfis")
            if url:
                uploaded_urls.append(url)

        document_url = ",".join(uploaded_urls) if uploaded_urls else None
                
        rfi = RFI.objects.create(
            project=project,
            created_by=user,
            description=description,
            trade=trade,
            document_url=document_url
        )
        
        serializer = DashboardRFISerializer(rfi, context={'request': request})
        return Response(serializer.data, status=status.HTTP_201_CREATED)

class DashboardRFIDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: dict})
    def get(self, request, pk):
        try:
            rfi = RFI.objects.get(pk=pk)
        except RFI.DoesNotExist:
            return Response({"error": "RFI not found"}, status=status.HTTP_404_NOT_FOUND)

        serializer = DashboardRFISerializer(rfi, context={'request': request})
        return Response(serializer.data, status=status.HTTP_200_OK)

class RFICloseView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=dict, responses={200: dict})
    def patch(self, request, pk):
        try:
            rfi = RFI.objects.get(pk=pk)
        except RFI.DoesNotExist:
            return Response({"error": "RFI not found"}, status=status.HTTP_404_NOT_FOUND)

        user = request.user
        active_role = request.headers.get("X-Active-Role") or getattr(user, 'active_role', user.role)

        is_creator = (rfi.created_by_id == user.id)
        is_project_director = (
            user.role == "project_director" or 
            active_role == "project_director" or 
            user.role_assignments.filter(role="project_director", project=rfi.project).exists() or
            user.role in ["admin", "super_admin", "managing_director"] or
            active_role in ["admin", "super_admin", "managing_director"] or
            user.is_superuser or user.is_staff
        )

        if is_project_director:
            has_project_access = (
                (user.company and rfi.project.company_id == user.company_id) or
                user.role_assignments.filter(project=rfi.project).exists() or
                user.accessible_projects.filter(id=rfi.project_id).exists() or
                user.is_superuser or user.is_staff
            )
            if not has_project_access:
                return Response({"error": "Unauthorized for this project"}, status=status.HTTP_403_FORBIDDEN)
        elif not is_creator:
            return Response(
                {"error": "Only the person who opened this RFI or the Project Director can close it."},
                status=status.HTTP_403_FORBIDDEN
            )
            
        rfi.status = 'CLOSED'
        rfi.save()
        
        serializer = DashboardRFISerializer(rfi, context={'request': request})
        return Response(serializer.data, status=status.HTTP_200_OK)

class RFIMessageCreateView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    @extend_schema(request=dict, responses={200: dict})
    def post(self, request, pk):
        try:
            rfi = RFI.objects.get(pk=pk)
        except RFI.DoesNotExist:
            return Response({"error": "RFI not found"}, status=status.HTTP_404_NOT_FOUND)
            
        text = request.data.get('text', '')

        raw_role = (
            request.data.get('author_role') or 
            request.headers.get('X-Active-Role') or 
            getattr(request.user, 'active_role', None) or 
            request.user.role
        )
        author_role = str(raw_role).lower().replace('-', '_').replace(' ', '_') if raw_role else request.user.role

        message = RFIMessage.objects.create(
            rfi=rfi,
            author=request.user,
            author_role=author_role,
            text=text
        )
        
        files = request.FILES.getlist('files')
        if not files:
            files = request.FILES.getlist('attachment') or request.FILES.getlist('document')
        if not files:
            single = request.FILES.get('attachment') or request.FILES.get('document') or request.FILES.get('file')
            if single:
                files = [single]

        uploaded_urls = []
        for f in files:
            url = save_uploaded_document(f, rfi.project_id, request, folder_name="rfis/messages")
            if url:
                uploaded_urls.append(url)

        if uploaded_urls:
            message.document_url = ",".join(uploaded_urls)
            message.save()
                
        serializer = RFIMessageSerializer(message, context={'request': request})
        return Response(serializer.data, status=status.HTTP_201_CREATED)

class RFIAssignTechnicalView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=dict, responses={200: dict})
    def patch(self, request, pk):
        user = request.user
        active_role = request.headers.get("X-Active-Role") or getattr(user, 'active_role', user.role)
        allowed_roles = [
            "contracts_manager", "manager", "managers", "supervisor",
            "admin", "project_admin", "super_admin", "managing_director", "project_director",
            "commercial_department", "technical_department"
        ]
        user_role_norm = str(user.role).lower().replace('-', '_').replace(' ', '_') if user.role else ''
        active_role_norm = str(active_role).lower().replace('-', '_').replace(' ', '_') if active_role else ''
        has_perm = (
            user_role_norm in allowed_roles or
            active_role_norm in allowed_roles or
            user.is_superuser or user.is_staff or
            user.role_assignments.filter(role__in=allowed_roles).exists()
        )
        if not has_perm:
            return Response({"error": "Unauthorized"}, status=status.HTTP_403_FORBIDDEN)

        try:
            rfi = RFI.objects.get(pk=pk)
        except RFI.DoesNotExist:
            return Response({"error": "RFI not found"}, status=status.HTTP_404_NOT_FOUND)

        raw_assigned = request.data.get("assigned_to_technical_department")
        if raw_assigned is None:
            raw_assigned = request.data.get("assigned")

        if isinstance(raw_assigned, str):
            assigned = raw_assigned.lower() in ["true", "1", "yes"]
        else:
            assigned = bool(raw_assigned)

        rfi.assigned_to_technical_department = assigned
        rfi.save()

        # Notify Technical Department if assigned
        if assigned and rfi.project and rfi.project.company:
            try:
                from app.account.models import Notification, UserAccount
                tech_users = UserAccount.objects.filter(
                    company=rfi.project.company,
                    role=UserAccount.Role.TECHNICAL_DEPARTMENT,
                    is_active=True
                )
                for tu in tech_users:
                    Notification.objects.create(
                        user=tu,
                        title="New RFI Assigned to Technical Department",
                        body=f"RFI {rfi.rfi_number} for project '{rfi.project.project_name}' has been assigned to your department.",
                        type=Notification.Type.INFO,
                    )
            except Exception as e:
                print(f"Could not create notification for Technical Department: {e}")

        serializer = DashboardRFISerializer(rfi, context={'request': request})
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(request=dict, responses={200: dict})
    def post(self, request, pk):
        return self.patch(request, pk)

    @extend_schema(request=dict, responses={200: dict})
    def put(self, request, pk):
        return self.patch(request, pk)


from .models import ProformaAccess
from .serializers import ProformaAccessSerializer

class ProformaAccessListView(APIView):
    permission_classes = [CanManageProjectRoles]

    @extend_schema(responses={200: dict})
    def get(self, request, pk):
        if request.user.role in ["admin", "project_admin"]:
            if not request.user.company:
                return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)
            project = Project.objects.filter(pk=pk, company=request.user.company).first()
        else:
            project = request.user.accessible_projects.filter(pk=pk).first()

        if not project:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        from app.account.models import UserAccount
        accesses = ProformaAccess.objects.filter(
            project=project,
            user__role=UserAccount.Role.EMPLOYEE,
            user__profile__is_approved=True
        )
        serializer = ProformaAccessSerializer(accesses, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(request=dict, responses={200: dict})
    def post(self, request, pk):
        if request.user.role in ["admin", "project_admin"]:
            if not request.user.company:
                return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)
            project = Project.objects.filter(pk=pk, company=request.user.company).first()
        else:
            project = request.user.accessible_projects.filter(pk=pk).first()

        if not project:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        user_ids = request.data.get('user_ids', [])
        if not isinstance(user_ids, list):
            return Response({"error": "user_ids must be a list."}, status=status.HTTP_400_BAD_REQUEST)

        created_count = 0
        from app.account.models import UserAccount
        target_company = request.user.company or project.company
        for u_id in user_ids:
            try:
                # Strictly require registered mobile app users (employee role) who are approved
                u = UserAccount.objects.filter(
                    id=u_id,
                    role=UserAccount.Role.EMPLOYEE,
                    is_active=True,
                    profile__is_approved=True
                ).filter(
                    Q(company=target_company) | (Q(company__company_name__iexact=target_company.company_name) if target_company and target_company.company_name else Q())
                ).first()
                if not u:
                    continue
                _, created = ProformaAccess.objects.get_or_create(project=project, user=u)
                if created:
                    created_count += 1
            except Exception:
                continue

        accesses = ProformaAccess.objects.filter(
            project=project,
            user__role=UserAccount.Role.EMPLOYEE,
            user__profile__is_approved=True
        )
        serializer = ProformaAccessSerializer(accesses, many=True)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class ProformaAccessDetailView(APIView):
    permission_classes = [CanManageProjectRoles]

    @extend_schema(request=dict, responses={200: dict})
    def patch(self, request, pk, access_pk):
        if request.user.role in ["admin", "project_admin"]:
            if not request.user.company:
                return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)
            project = Project.objects.filter(pk=pk, company=request.user.company).first()
        else:
            project = request.user.accessible_projects.filter(pk=pk).first()

        if not project:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        try:
            access = ProformaAccess.objects.get(pk=access_pk, project=project)
        except ProformaAccess.DoesNotExist:
            return Response({"error": "Access not found."}, status=status.HTTP_404_NOT_FOUND)

        is_active = request.data.get('is_active')
        if is_active is not None:
            access.is_active = bool(is_active)
            access.save()

        serializer = ProformaAccessSerializer(access)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(responses={200: dict})
    def delete(self, request, pk, access_pk):
        if request.user.role in ["admin", "project_admin"]:
            if not request.user.company:
                return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)
            project = Project.objects.filter(pk=pk, company=request.user.company).first()
        else:
            project = request.user.accessible_projects.filter(pk=pk).first()

        if not project:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        try:
            access = ProformaAccess.objects.get(pk=access_pk, project=project)
            access.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        except ProformaAccess.DoesNotExist:
            return Response({"error": "Access not found."}, status=status.HTTP_404_NOT_FOUND)


from .models import LoadingClearingAccess
from .serializers import LoadingClearingAccessSerializer

class LoadingClearingAccessListView(APIView):
    permission_classes = [CanManageProjectRoles]

    @extend_schema(responses={200: dict})
    def get(self, request, pk):
        if request.user.role in ["admin", "project_admin"]:
            if not request.user.company:
                return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)
            project = Project.objects.filter(pk=pk, company=request.user.company).first()
        else:
            project = request.user.accessible_projects.filter(pk=pk).first()

        if not project:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        accesses = LoadingClearingAccess.objects.filter(project=project)
        serializer = LoadingClearingAccessSerializer(accesses, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(request=dict, responses={200: dict})
    def post(self, request, pk):
        if request.user.role in ["admin", "project_admin"]:
            if not request.user.company:
                return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)
            project = Project.objects.filter(pk=pk, company=request.user.company).first()
        else:
            project = request.user.accessible_projects.filter(pk=pk).first()

        if not project:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        user_ids = request.data.get('user_ids', [])
        if not isinstance(user_ids, list):
            return Response({"error": "user_ids must be a list."}, status=status.HTTP_400_BAD_REQUEST)

        created_count = 0
        from app.account.models import UserAccount
        for u_id in user_ids:
            try:
                u = UserAccount.objects.get(id=u_id, company=request.user.company)
                _, created = LoadingClearingAccess.objects.get_or_create(project=project, user=u)
                if created:
                    created_count += 1
            except UserAccount.DoesNotExist:
                continue

        accesses = LoadingClearingAccess.objects.filter(project=project)
        serializer = LoadingClearingAccessSerializer(accesses, many=True)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class LoadingClearingAccessDetailView(APIView):
    permission_classes = [CanManageProjectRoles]

    @extend_schema(request=dict, responses={200: dict})
    def patch(self, request, pk, access_pk):
        if request.user.role in ["admin", "project_admin"]:
            if not request.user.company:
                return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)
            project = Project.objects.filter(pk=pk, company=request.user.company).first()
        else:
            project = request.user.accessible_projects.filter(pk=pk).first()

        if not project:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        try:
            access = LoadingClearingAccess.objects.get(pk=access_pk, project=project)
        except LoadingClearingAccess.DoesNotExist:
            return Response({"error": "Access not found."}, status=status.HTTP_404_NOT_FOUND)

        is_active = request.data.get('is_active')
        if is_active is not None:
            access.is_active = bool(is_active)
            access.save()

        serializer = LoadingClearingAccessSerializer(access)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(responses={200: dict})
    def delete(self, request, pk, access_pk):
        if request.user.role in ["admin", "project_admin"]:
            if not request.user.company:
                return Response({"error": "Admin has no associated company."}, status=status.HTTP_400_BAD_REQUEST)
            project = Project.objects.filter(pk=pk, company=request.user.company).first()
        else:
            project = request.user.accessible_projects.filter(pk=pk).first()

        if not project:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        try:
            access = LoadingClearingAccess.objects.get(pk=access_pk, project=project)
            access.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        except LoadingClearingAccess.DoesNotExist:
            return Response({"error": "Access not found."}, status=status.HTTP_404_NOT_FOUND)
