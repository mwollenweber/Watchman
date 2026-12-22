from django.contrib import admin
from django.urls import include, path
from django.views.generic import RedirectView
from Watchman import dashboard, views

urlpatterns = [
    path("", dashboard.index, name="index"),
    path("dashboard/", dashboard.dashboard, name="dashboard"),
    path("dashboard/matches/<int:match_id>/", dashboard.match_action, name="match_action"),
    path("dashboard/domains/<int:owned_id>/remove/", dashboard.owned_domain_remove, name="owned_domain_remove"),
    path("dashboard/team/", dashboard.team, name="team"),
    path("dashboard/team/<int:member_id>/", dashboard.team_action, name="team_action"),
    path("dashboard/alerts/", dashboard.alerts, name="alerts"),
    # Sign-in is by emailed one-time code; see the accounts app.
    path("accounts/", include("accounts.urls")),
    path("register/", RedirectView.as_view(pattern_name="accounts:login", query_string=True)),
    path("logout", RedirectView.as_view(pattern_name="accounts:logout", query_string=True)),
    path("admin/login/", RedirectView.as_view(pattern_name="accounts:login", query_string=True)),
    path("api/zonestatus/", views.zone_status),
    path("api/hits/", views.hits),
    path("api/public_hits/", views.public_hits),
    path("api/search/", views.search),
    path("api/isnod/", views.is_nod),
    path("api/newdomains/", views.new_domains),
    path("api/newcerts/", views.new_certs, {"as_json": True}),
    path("newcerts/", views.new_certs, name="new_certs"),
    path("newdomainfiles/", views.newdomain_files, name="newdomain_files"),
    path("newdomainfiles/<str:key>", views.newdomain_file, name="newdomain_file"),
    path("admin/", admin.site.urls),
]
