from django.contrib import admin, messages
from django.db.models import Count
from Watchman import onboarding
from Watchman.models import (
    NewDomain,
    Client,
    Match,
    Search,
    Domain,
    WebPage,
    WhoisRecord,
    PingRecord,
    ZoneList,
    ClientUser,
    Watch,
    WatchResult,
    AlertConfig,
    NewCert,
    CTLog,
    OwnedDomain,
)


admin.site.register(NewDomain)
admin.site.register(Match)
admin.site.register(Domain)
admin.site.register(WebPage)
admin.site.register(WhoisRecord)
admin.site.register(PingRecord)
admin.site.register(ZoneList)
admin.site.register(Watch)
admin.site.register(WatchResult)
admin.site.register(AlertConfig)
admin.site.register(OwnedDomain)


class PendingFilter(admin.SimpleListFilter):
    title = "approval"
    parameter_name = "approval"

    def lookups(self, request, model_admin):
        return [("pending", "Waiting for approval"), ("approved", "Approved")]

    def queryset(self, request, queryset):
        if self.value() == "pending":
            return queryset.filter(is_active=False, approved_at__isnull=True)
        if self.value() == "approved":
            return queryset.filter(approved_at__isnull=False)
        return queryset


@admin.register(Client)
class ClientAdmin(admin.ModelAdmin):
    # Self-registered clients arrive here inactive. Approving one (the action,
    # or ticking "Is active") starts its monitoring.
    list_display = ["name", "domain", "is_active", "is_verified", "users", "created", "approved_at"]
    list_filter = [PendingFilter, "is_active", "is_verified"]
    search_fields = ["name", "domain"]
    readonly_fields = ["created", "approved_at", "approved_by"]
    actions = ["approve", "reject", "deactivate"]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(user_count=Count("clientuser"))

    @admin.display(ordering="user_count")
    def users(self, obj):
        return obj.user_count

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if obj.is_active:
            if change and "is_active" in form.changed_data:
                # Switched back on: its searches missed the names that
                # arrived meanwhile
                onboarding.restart_searches(obj)
            onboarding.approve_client(obj, approved_by=request.user)

    @admin.action(description="Approve selected clients")
    def approve(self, request, queryset):
        count = 0
        for client in queryset:
            onboarding.approve_client(client, approved_by=request.user)
            count += 1
        self.message_user(
            request,
            f"Approved {count} client{'s' if count != 1 else ''}. Their first "
            "results appear after the next run_searches.",
        )

    @admin.action(description="Turn down selected sign-ups (blocks the domain)")
    def reject(self, request, queryset):
        count = 0
        for client in queryset:
            try:
                onboarding.reject_client(client, rejected_by=request.user)
                count += 1
            except onboarding.NotPendingError as exc:
                self.message_user(
                    request, f"{exc} Use \"Stop monitoring\" for it instead.", messages.ERROR
                )
        if count:
            self.message_user(
                request,
                f"Turned down {count} sign-up{'s' if count != 1 else ''}. "
                "Their domains can't register until you remove the rule "
                "under Email domain rules.",
            )

    @admin.action(description="Stop monitoring selected clients")
    def deactivate(self, request, queryset):
        count = queryset.update(is_active=False)
        self.message_user(request, f"Stopped monitoring {count} client{'s' if count != 1 else ''}.")


@admin.register(ClientUser)
class ClientUserAdmin(admin.ModelAdmin):
    list_display = ["user", "client", "is_approved", "declined_at", "email_alerts", "created"]
    list_filter = ["is_approved", ("declined_at", admin.EmptyFieldListFilter)]
    search_fields = ["user__email", "client__name", "client__domain"]
    readonly_fields = ["created", "approved_by"]
    actions = ["approve", "decline"]

    @admin.action(description="Decline or remove selected memberships")
    def decline(self, request, queryset):
        # Not the same as deleting them: a deleted request is set up again,
        # and the admins emailed again, on the user's next visit
        count = 0
        for membership in queryset.select_related("client", "user"):
            onboarding.decline_member(membership)
            count += 1
        self.message_user(
            request,
            f"Declined {count} membership{'s' if count != 1 else ''}. They stay "
            "listed as declined, and can be approved later.",
        )

    @admin.action(description="Approve selected memberships")
    def approve(self, request, queryset):
        for membership in queryset.select_related("client", "user"):
            try:
                onboarding.approve_member(membership, approved_by=request.user)
            except onboarding.SeatLimitError as exc:
                self.message_user(request, f"{membership.user.email}: {exc}", messages.ERROR)


@admin.register(Search)
class SearchAdmin(admin.ModelAdmin):
    list_display = ["client", "method", "criteria", "database", "is_active", "backfilled_at"]
    list_filter = ["method", "database", "is_active"]
    search_fields = ["criteria", "client__name"]
    actions = ["rerun"]

    def save_model(self, request, obj, form, change):
        # A search that now looks for something else, or that was switched
        # off while names arrived, has to read the names already collected
        # again
        if change and {
            "criteria", "method", "tolerance", "database", "is_active", "is_approved"
        } & set(form.changed_data):
            obj.backfilled_at = None
        super().save_model(request, obj, form, change)

    @admin.action(description="Run selected searches again over every collected name")
    def rerun(self, request, queryset):
        count = queryset.update(backfilled_at=None)
        self.message_user(
            request,
            f"{count} search{'es' if count != 1 else ''} will start over on the next run_searches.",
        )


@admin.register(NewCert)
class NewCertAdmin(admin.ModelAdmin):
    list_display = ["name", "issuer", "not_before", "log", "created"]
    list_filter = ["is_ignored", "is_processed", "is_wildcard"]
    search_fields = ["name"]
    show_full_result_count = False


@admin.register(CTLog)
class CTLogAdmin(admin.ModelAdmin):
    list_display = [
        "name",
        "operator",
        "enabled",
        "is_current",
        "status",
        "position",
        "tree_size",
        "entries_skipped",
        "last_updated",
    ]
    list_filter = ["enabled", "is_current", "status", "operator", "is_tiled"]
    search_fields = ["name"]
