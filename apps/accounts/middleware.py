"""Sesiones que no vencen mientras se usan; idioma y zona horaria de cada usuario; confinamiento de
los invitados a su clase.

`LocaleMiddleware` ya eligió un idioma con la cookie o el navegador; aquí manda la preferencia
guardada del usuario. La zona horaria la detecta el navegador (base.html la deja en una cookie):
la primera vez que llega con sesión iniciada se guarda en la cuenta, y desde entonces solo cambia
en Preferencias.
"""

import time
from functools import cache
from zoneinfo import ZoneInfo, available_timezones

from asgiref.sync import iscoroutinefunction, markcoroutinefunction, sync_to_async
from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import redirect, resolve_url
from django.utils import timezone, translation
from django.utils.decorators import sync_and_async_middleware
from django.utils.translation import gettext as _

from .readonly import viewing

#: La sesión de quien usa la plataforma se renueva, como mucho, una vez en este lapso (segundos).
RENEW_EVERY = 24 * 60 * 60
RENEWED_KEY = "policlase_renewed"


def renew(request) -> None:
    """Renueva la sesión de quien la está usando, una vez al día.

    Django le da a cada sesión una vida fija (`SESSION_COOKIE_AGE`, dos semanas) que se cuenta desde
    la última vez que se guardó, y solo la guarda cuando cambia. Una sesión iniciada en clase vencía
    entonces dos semanas después, a la misma hora y en plena clase: así perdió un estudiante todas
    sus respuestas del Examen 01 (2026-12-01), con el autoguardado redirigido al ingreso. Anotar la
    hora de la renovación cambia la sesión, y Django la guarda con dos semanas más desde ese uso.
    Una vez al día y no en cada petición (`SESSION_SAVE_EVERY_REQUEST`): el autoguardado y las
    clases en vivo hacen muchas peticiones, y cada guardado es una escritura en la base.
    """
    now = int(time.time())
    if now - request.session.get(RENEWED_KEY, 0) >= RENEW_EVERY:
        request.session[RENEWED_KEY] = now


def login_needed(request, response):
    """A `fetch` sin sesión, un 401 en vez de la redirección al ingreso.

    `fetch` sigue las redirecciones: la página de ingreso llegaba como una respuesta correcta, y el
    autoguardado la tomaba por una falla de conexión. Con el 401, la página sabe que la sesión se
    cerró y puede pedirle al estudiante que vuelva a ingresar sin perder lo escrito.
    """
    if (response.status_code == 302 and request.headers.get("X-Requested-With") == "fetch"
            and response.get("Location", "").startswith(resolve_url(settings.LOGIN_URL))):
        return JsonResponse({"error": _("Su sesión se cerró. Ingrese de nuevo para continuar."),
                             "login": True}, status=401)
    return response


@sync_and_async_middleware
def keep_session_middleware(get_response):
    """`renew` y `login_needed`. Va después de `AuthenticationMiddleware` y antes de la vista de solo
    lectura, que reemplaza al usuario: se renueva la sesión de quien la inició, no la del estudiante
    que se está mirando."""
    if iscoroutinefunction(get_response):
        async def middleware(request):
            if (await request.auser()).is_authenticated:
                await sync_to_async(renew)(request)
            return login_needed(request, await get_response(request))
    else:
        def middleware(request):
            if request.user.is_authenticated:
                renew(request)
            return login_needed(request, get_response(request))
    return middleware

#: Lo único que ve un invitado: la clase en vivo y lo necesario para mostrarla.
GUEST_PATHS = ("/en-vivo/", "/static/", "/i18n/", "/idioma/", "/tema/", "/cuenta/logout/", "/acerca/")


@cache
def timezone_names() -> frozenset[str]:
    return frozenset(available_timezones())  # recorre el disco: una sola vez por proceso


def valid_timezone(name: str | None) -> str:
    return name if name and name in timezone_names() else ""


def _apply(request, user) -> bool:
    """Activa idioma y zona; devuelve True si hay que guardar la zona detectada en la cuenta."""
    detected = valid_timezone(request.COOKIES.get(settings.TIMEZONE_COOKIE))
    save = False
    tz_name = detected
    # En la vista de solo lectura mandan el navegador y las cookies de quien mira, y nada se guarda
    # en la cuenta del estudiante (apps.accounts.readonly).
    if user.is_authenticated and not viewing(request):
        if user.language:
            translation.activate(user.language)
            request.LANGUAGE_CODE = user.language
        if user.timezone:
            tz_name = user.timezone
        elif detected:
            user.timezone, save = detected, True
    if tz_name:
        timezone.activate(ZoneInfo(tz_name))
    else:
        timezone.deactivate()
    return save


def _guest_redirect(request, user):
    """Un invitado fuera de la clase vuelve a su clase (o sale, si ya no tiene ninguna)."""
    if not (user.is_authenticated and user.is_guest) or request.path.startswith(GUEST_PATHS):
        return None
    from apps.live.models import Participant

    last = Participant.objects.filter(student=user).order_by("-joined_at").first()
    return redirect("live_student", pk=last.session_id) if last else redirect("account_logout")


class PreferencesMiddleware:
    sync_capable = async_capable = True

    def __init__(self, get_response):
        self.get_response = get_response
        if iscoroutinefunction(get_response):
            markcoroutinefunction(self)

    def __call__(self, request):
        if iscoroutinefunction(self):
            return self.__acall__(request)
        if _apply(request, request.user):
            request.user.save(update_fields=["timezone"])
        return _guest_redirect(request, request.user) or self.get_response(request)

    async def __acall__(self, request):
        user = await request.auser()
        if _apply(request, user):
            await sync_to_async(user.save)(update_fields=["timezone"])
        if user.is_authenticated and user.is_guest:
            response = await sync_to_async(_guest_redirect)(request, user)
            if response:
                return response
        return await self.get_response(request)
