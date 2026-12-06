from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect
from django.urls import include, path

from accounts.views import ArenaPasswordChangeView


@login_required
def home(request):
    u = request.user
    if u.is_arena_admin:
        return redirect("admin_dashboard")
    if u.role == "desk":
        return redirect("desk_checkin")
    return redirect("org_arena")


urlpatterns = [
    path("", home, name="home"),
    path("login/", auth_views.LoginView.as_view(template_name="login.html", redirect_authenticated_user=True), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("password/", ArenaPasswordChangeView.as_view(), name="password_change"),
    path("django-admin/", admin.site.urls),
    path("", include("arena.urls")),
]
