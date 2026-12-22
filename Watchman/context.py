from Watchman.onboarding import membership_for


def membership(request):
    # For the navigation bar: which client pages the signed-in user can open
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return {}
    member = membership_for(user)
    return {
        "membership": member,
        "has_client_access": bool(
            member and member.is_approved and member.client.is_active
        ),
    }
