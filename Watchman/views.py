import logging
from datetime import datetime, timedelta, timezone
from django.http import HttpResponse, JsonResponse, Http404
from django.contrib.auth.decorators import login_required
from django.contrib.auth.decorators import permission_required
from django.contrib.auth import authenticate, logout  # , login
from django.shortcuts import render, redirect
from django.template import loader
from django.contrib.auth.forms import (
    AuthenticationForm,
    UserCreationForm,
)
from django.contrib.auth import login as auth_login
from django.views.decorators.http import require_http_methods
from Watchman.models import Domain, ZoneList, Match, ClientUser, NewDomain, NewCert, CTLog
from Watchman.enrichments.vt import VT
from Watchman.tools import (
    NEWDOMAIN_FILE_RE,
    list_newdomain_files,
    latest_newdomain_files,
    newdomain_file_url,
)
from Watchman.settings import BASE_URL


logger = logging.getLogger(__name__)


def current_datetime(request):
    now = datetime.now(timezone.utc)
    return JsonResponse({"status": "ok", "now": f"{now.isoformat()}"})


@require_http_methods(["GET"])
def index(request):
    if request.content_type == "application/json":
        return JsonResponse({"status": "ok"})
    else:
        template = loader.get_template("base.html")
        context = {}
        return HttpResponse(template.render(context, request))


def logout_view(request):
    logout(request)
    return redirect("index")


@require_http_methods(["GET", "POST"])
def signup(request):
    if request.user.is_authenticated:
        return redirect(index)

    if request.method == "POST":
        form = UserCreationForm(request.POST)
        if form.is_valid():
            user = form.save()
            auth_login(request, user)
            return redirect(index)
    else:
        form = UserCreationForm()
    context = {
        "form": form,
    }
    return render(request, "signup.html", context)


@require_http_methods(["GET", "POST"])
def login(request):
    if request.user.is_authenticated:
        return redirect(index)

    if request.method == "POST":
        form = AuthenticationForm(request, request.POST)
        if form.is_valid():
            auth_login(request, form.get_user())
            return redirect(request.GET.get("next") or index)
    else:
        form = AuthenticationForm()
    context = {
        "form": form,
    }
    return render(request, "login.html", context)


@permission_required("is_superuser")
def zone_status(request):
    zone_list = ZoneList.objects.filter(enabled=True).all()
    ret_list = []
    for zone in zone_list:
        ret_list.append(
            {
                "name": zone.name,
                "status": zone.status,
                "enabled": zone.enabled,
                "update_interval": zone.update_interval,
                "last_updated": zone.last_updated,
                "last_completed": zone.last_completed,
                "last_diffed": zone.last_diffed,
                "last_error": zone.last_error,
                # 'error_message': zone.error_messsage,
            }
        )
    ret = {"status": "success", "count": len(ret_list), "zones": ret_list}
    return JsonResponse(ret)


@login_required()
@require_http_methods(["GET"])
def is_nod(request):
    value = request.GET.get("value", "example.com")
    data = NewDomain.objects.filter(domain__icontains=value).first()
    if data:
        return JsonResponse(
            {
                "status": "success",
                "domain": value,
                "tld": data.tld,
                "found": True,
                "is_nod": True,
                "created": data.created,
            }
        )
    else:
        return JsonResponse(
            {
                "status": "success",
                "domain": value,
                "found": False,
                "is_nod": False,
            }
        )


@login_required()
@require_http_methods(["GET"])
def search(request):
    required_params = ["value", "type"]
    ret = {
        "status": "error",
    }

    value = request.GET.get("value", None)
    search_type = request.GET.get("search_type", None)
    results = []

    if search_type == "new_domain":
        data = NewDomain.objects.filter(domain__icontains=value).all()
        for d in data:
            results.append(d.to_dict())
    # fixme we're not doing a domain table
    elif search_type == "domain":
        data = Domain.objects.filter(domain__icontains=value).all()
        for d in data:
            results.append(d.to_dict())
    elif search_type == "new_cert":
        data = NewCert.objects.filter(name__icontains=value)[:1000]
        for d in data:
            results.append(d.to_dict())
    elif search_type == "nod":
        return is_nod(request)
    elif search_type == "fqdn":
        logger.warn("search type fqdn todo")

    return JsonResponse(
        {
            "status": "success",
            "search_type": search_type,
            "results": results,
            "count": len(results),
        }
    )


@require_http_methods(["GET"])
def new_domains(request):
    # fixme - this is slow. Lets build this dataset daily and just return a file
    results = []
    threshold = datetime.now(timezone.utc) - timedelta(days=30)
    for domain in NewDomain.objects.filter(
        created__gte=threshold, is_expired=False, is_ignored=False
    ).order_by("created"):
        results.append(
            {
                "domain": f"{domain.domain}",
                "created": f"{domain.created}",
                "tld": f"{domain.tld}",
            }
        )
    ret = {
        "status": "success",
        "count": len(results),
        "results": results,
    }
    return JsonResponse(ret)


@require_http_methods(["GET"])
def public_hits(request):
    threshold = datetime.now(timezone.utc) - timedelta(days=30)
    hit_list = Match.objects.filter(
        created__gte=threshold, is_public=True, is_reviewed=True, is_fp=False
    ).all()
    ret_list = []
    for hit in hit_list:
        ret = {
            "id": hit.id,
            "domain": hit.domain,
            "created": hit.created,
            "modified": hit.last_modified,
            "has_mx": hit.has_mx,
            "has_website": hit.has_website,
        }
        ret_list.append(ret)
    return JsonResponse({"status": "success", "count": len(ret_list), "hits": ret_list})


@require_http_methods(["GET"])
@login_required()
def hits(request):
    event_id = request.GET.get("id", None)
    enrich = request.GET.get("enrich", False)
    if request.user.is_superuser:
        if event_id:
            hit_list = Match.objects.filter(id=event_id)
        else:
            hit_list = Match.objects.all()
    else:
        myuser = ClientUser.objects.filter(user=request.user).first()
        if event_id:
            hit_list = Match.objects.filter(id=event_id, client=myuser.client).all()
        else:
            hit_list = Match.objects.filter(client=myuser.client).all()

    ret_list = []
    for hit in hit_list:
        ret = {
            "id": hit.id,
            "domain": hit.domain,
            "created": hit.created,
            "modified": hit.last_modified,
            "is_new": hit.is_new,
            "is_reviewed": hit.is_reviewed,
            "is_fp": hit.is_fp,
            "client": hit.client.name,
            "has_mx": hit.has_mx,
            "has_website": hit.has_website,
            "has_alerted": hit.has_alerted,
            "search_method": hit.search.method,
            "edit_link": f"{BASE_URL}/admin/Watchman/match/{hit.id}/",
        }
        if enrich:
            vt_data = VT().lookup_domain(hit.domain)
            ret["enrichments"] = {
                "virustotal": vt_data,
            }
        ret_list.append(ret)
    return JsonResponse({"status": "success", "count": len(ret_list), "hits": ret_list})


@require_http_methods(["GET"])
@login_required()
def view_alerts(request):
    # request.user
    # alert_id
    return JsonResponse(status=200)


@require_http_methods(["GET"])
@login_required()
def newdomain_files(request):
    # Lists the new-domain files in S3 for ?date=YYYY-MM-DD, or the latest day.
    # Add ?format=json for JSON.
    day = request.GET.get("date")
    if day:
        try:
            day = datetime.strptime(day, "%Y-%m-%d").date()
        except ValueError:
            return HttpResponse("date must be YYYY-MM-DD", status=400)
        files = list_newdomain_files(day)
    else:
        day, files = latest_newdomain_files()

    if request.GET.get("format") == "json":
        return JsonResponse(
            {
                "status": "success",
                "date": f"{day}" if day else None,
                "count": len(files),
                "files": files,
            }
        )
    context = {
        "title": "New Domain Files",
        "day": day,
        "files": files,
        "total_size": sum(f["size"] for f in files),
    }
    return render(request, "newdomain_files.html", context)


@require_http_methods(["GET"])
@login_required()
def newdomain_file(request, key):
    if not NEWDOMAIN_FILE_RE.match(key):
        raise Http404()
    return redirect(newdomain_file_url(key))


@require_http_methods(["GET"])
@login_required()
def new_certs(request, as_json=False):
    # Hostnames from newly logged certificates, newest first. ?q= filters by
    # substring, ?page= and ?per_page= page through them, ?format=json for JSON.
    q = request.GET.get("q", "").strip().lower()
    certs = NewCert.objects.filter(is_ignored=False).order_by("-created", "name")
    if q:
        certs = certs.filter(name__icontains=q)
    try:
        per_page = min(max(int(request.GET.get("per_page", 100)), 1), 1000)
    except ValueError:
        per_page = 100
    try:
        number = max(int(request.GET.get("page", 1)), 1)
    except ValueError:
        number = 1
    # The table holds millions of rows, so there is no COUNT(*) here: one row
    # past the page says whether there is a next page.
    offset = (number - 1) * per_page
    rows = list(certs[offset : offset + per_page + 1])
    has_next = len(rows) > per_page
    page = rows[:per_page]

    if as_json or request.GET.get("format") == "json":
        results = [
            {
                "name": c.name,
                "is_wildcard": c.is_wildcard,
                "issuer": c.issuer,
                "serial": c.serial,
                "not_before": c.not_before,
                "not_after": c.not_after,
                "is_precert": c.is_precert,
                "log": c.log,
                "log_index": c.log_index,
                "logged_at": c.logged_at,
                "created": c.created,
            }
            for c in page
        ]
        return JsonResponse(
            {
                "status": "success",
                "count": len(results),
                "page": number,
                "has_next": has_next,
                "results": results,
            }
        )
    context = {
        "title": "New Certificates",
        "q": q,
        "page": page,
        "number": number,
        "per_page": per_page,
        "has_next": has_next,
        "logs": CTLog.objects.filter(enabled=True, is_current=True).count(),
    }
    return render(request, "newcerts.html", context)
