"""Thin HTML route adapters for :class:`RebalancerApplication`."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from typing import Any, Optional

from fastapi import APIRouter, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.background import BackgroundTask
from starlette.datastructures import FormData

from ..accounts import AccountConfig
from ..application import NotificationSettingsChange, RebalancerApplication
from ..results import WorkAction
from ..run_detail_presentation import build_run_detail_view
from ..services.account_manager import ReadinessError
from ..services.work_manager import UnknownAccountError
from ..state.models import NotificationPostFormat, NotificationProvider, WorkSource
from ..state.sqlite import OutstandingWorkError, StateError
from .auth import AuthenticationService, SessionContext


@dataclass(frozen=True)
class AccountFormRow:
    account_id: str
    enabled: bool
    strategy_name: str
    replacement_set: Optional[str]
    discovered: bool


@dataclass(frozen=True)
class SubmittedAccountForm:
    rows: tuple[AccountFormRow, ...]
    accounts: tuple[AccountConfig, ...]
    editable_account_ids: frozenset[str]
    field_errors: dict[str, dict[str, str]]
    error_summary: tuple[str, ...]


def _notification_destination_field(provider: object) -> str:
    return "topic" if provider == NotificationProvider.NTFY else "post_url"


def account_sort_key(account_id: str) -> tuple[tuple[int, int | str], ...]:
    """Order account numbers alphanumerically, comparing digit runs by value."""
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part)
        for part in re.split(r"(\d+)", account_id)
    )


def _page_number(value: str) -> int:
    """Tolerate hand-edited history URLs; anything unusable means page one."""
    try:
        return max(int(value), 1)
    except ValueError:
        return 1


def _parse_notification_form(form: FormData) -> NotificationSettingsChange:
    provider = form.get("provider")
    return NotificationSettingsChange.model_validate(
        {
            "enabled": form.get("enabled") == "on",
            "provider": provider,
            "destination": form.get(_notification_destination_field(provider), ""),
            "post_format": (
                form.get("post_format", NotificationPostFormat.TEXT)
                if provider == NotificationProvider.WEBHOOK
                else NotificationPostFormat.TEXT
            ),
        }
    )


def _notification_field_errors(exc: ValidationError, form: FormData) -> dict[str, str]:
    destination_field = _notification_destination_field(form.get("provider"))
    errors = {}
    for detail in exc.errors(include_input=False, include_url=False):
        location = detail["loc"]
        if not location:
            errors[destination_field] = detail["msg"].removeprefix("Value error, ")
        elif location[0] == "provider":
            errors["provider"] = "Choose Ntfy or Webhook."
        elif location[0] == "post_format":
            errors["post_format"] = "Choose Text or JSON for the webhook format."
        else:
            errors[destination_field] = "Enter a topic or webhook URL as text."
    return errors


def build_router(
    application: RebalancerApplication,
    auth: AuthenticationService,
    templates: Jinja2Templates,
) -> APIRouter:
    router = APIRouter()

    def page(
        request: Request,
        name: str,
        context: dict[str, Any],
        session: SessionContext,
        *,
        status_code: int = 200,
    ) -> HTMLResponse:
        response = templates.TemplateResponse(
            request=request,
            name=name,
            context={
                "csrf_token": session.csrf_token,
                "mode": application.settings.trading_mode.upper(),
                **context,
            },
            status_code=status_code,
        )
        auth.set_cookie(response, session, request)
        return response

    def authenticated(request: Request) -> Optional[SessionContext]:
        return auth.get_session(request, require_authenticated=True)

    def login_redirect() -> RedirectResponse:
        return RedirectResponse("/login", status_code=303)

    def forbidden() -> HTMLResponse:
        return HTMLResponse("Request rejected.", status_code=403)

    def notification_context(form: FormData | None = None) -> dict[str, Any]:
        settings = application.notification_settings()
        provider = form.get("provider") if form is not None else None
        post_format = (
            form.get("post_format", NotificationPostFormat.TEXT)
            if form is not None and provider == NotificationProvider.WEBHOOK
            else None
        )
        return {
            "enabled": settings.enabled if form is None else form.get("enabled") == "on",
            "provider": provider if provider in NotificationProvider else settings.provider,
            "topic": settings.destination if settings.provider is NotificationProvider.NTFY else "",
            "post_format": (
                post_format if post_format in NotificationPostFormat else settings.post_format
            ),
            "saved_provider": settings.provider if settings.destination else None,
        }

    def work_conflict(
        request: Request,
        session: SessionContext,
        error: OutstandingWorkError,
    ) -> HTMLResponse:
        return page(
            request,
            "error.html",
            {
                "message": (
                    "This account already has a pending action of this type."
                ),
                "link_href": f"/work/{error.existing.work_id}",
                "link_text": "View pending action",
            },
            session,
            status_code=409,
        )

    async def submitted_accounts(request: Request) -> SubmittedAccountForm:
        form = await request.form()
        ids = {
            str(key)[len("strategy_") :]
            for key in form.keys()
            if str(key).startswith("strategy_")
        }
        rows: list[AccountFormRow] = []
        accounts: list[AccountConfig] = []
        field_errors: dict[str, dict[str, str]] = {}
        summary: list[str] = []
        labels = {
            "account_id": "Account",
            "strategy_name": "Strategy",
            "replacement_set": "Replacement Set",
            "enabled": "Enabled",
        }
        for account_id in sorted(ids, key=account_sort_key):
            strategy = str(form.get(f"strategy_{account_id}", ""))
            replacement = str(form.get(f"replacement_{account_id}", "")) or None
            row = AccountFormRow(
                account_id=account_id,
                enabled=form.get(f"enabled_{account_id}") == "on",
                strategy_name=strategy,
                replacement_set=replacement,
                discovered=False,
            )
            rows.append(row)
            try:
                accounts.append(
                    AccountConfig(
                        account_id=row.account_id,
                        type=application.settings.trading_mode,
                        enabled=row.enabled,
                        strategy_name=row.strategy_name,
                        replacement_set=row.replacement_set,
                    )
                )
            except ValidationError as exc:
                errors = field_errors.setdefault(account_id, {})
                for detail in exc.errors(include_url=False):
                    field = str(detail["loc"][0]) if detail.get("loc") else "account_id"
                    message = str(detail.get("msg") or "Invalid value.")
                    errors[field] = message
                    summary.append(
                        f"Account {account_id or '(blank)'} — {labels.get(field, field)}: {message}"
                    )
        return SubmittedAccountForm(
            rows=tuple(rows),
            accounts=tuple(accounts),
            editable_account_ids=frozenset(
                str(account_id) for account_id in form.getlist("editable_account_id")
            ),
            field_errors=field_errors,
            error_summary=tuple(summary),
        )

    def account_context(
        *,
        discovery=None,
        error: Optional[str] = None,
        message: Optional[str] = None,
        message_title: str = "Accounts updated",
        rows_override: Optional[tuple[AccountFormRow, ...]] = None,
        editable_account_ids: Optional[frozenset[str]] = None,
        field_errors: Optional[dict[str, dict[str, str]]] = None,
        error_summary: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        stored = {account.account_id: account for account in application.list_accounts()}
        discovered = set(discovery.accounts) if discovery is not None else set()
        rows = list(rows_override or ())
        if rows_override is None:
            for account_id in sorted(set(stored) | discovered, key=account_sort_key):
                account = stored.get(account_id)
                rows.append(
                    AccountFormRow(
                        account_id=account_id,
                        enabled=account.enabled if account is not None else True,
                        strategy_name=account.strategy_name if account is not None else "",
                        replacement_set=account.replacement_set if account is not None else None,
                        discovered=account_id in discovered,
                    )
                )
        editable = (
            frozenset(
                account_id for account_id in discovered if account_id not in stored
            )
            if editable_account_ids is None
            else frozenset(
                account_id
                for account_id in editable_account_ids
                if account_id in {row.account_id for row in rows}
            )
        )
        strategy_catalog = (
            tuple(discovery.strategies)
            if discovery is not None
            else tuple(getattr(application, "strategy_catalog", lambda: ())())
        )
        replacement_sets = (
            tuple(discovery.replacement_sets)
            if discovery is not None
            else tuple(getattr(application, "replacement_sets", lambda: ())())
        )
        return {
            "rows": rows,
            "stored_account_ids": frozenset(stored),
            "summaries": application.account_card_summaries(),
            "editable_account_ids": editable,
            "adding_accounts": any(account_id not in stored for account_id in editable),
            "editing_saved_accounts": any(account_id in stored for account_id in editable),
            "account_add": application.account_add_availability(),
            "discovery": discovery,
            "strategies": strategy_catalog,
            "strategy_names": frozenset(strategy.name for strategy in strategy_catalog),
            "replacement_sets": replacement_sets,
            "replacement_names": frozenset(
                replacement.name for replacement in replacement_sets
            ),
            "error": error,
            "message": message,
            "message_title": message_title,
            "field_errors": field_errors or {},
            "error_summary": error_summary,
            "save_action": "/accounts/save",
        }

    @router.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request) -> Response:
        existing = authenticated(request)
        if existing is not None:
            return RedirectResponse("/", status_code=303)
        session = auth.get_session(request, ensure=True)
        assert session is not None
        return page(request, "login.html", {"error": None}, session)

    @router.post("/login", response_class=HTMLResponse)
    async def login(
        request: Request,
        username: str = Form(""),
        password: str = Form(""),
        csrf_token: str = Form(""),
    ) -> Response:
        session = auth.validate_anonymous_post(request, csrf_token)
        if session is None:
            return forbidden()
        logged_in, status = auth.login(
            session,
            username=username,
            password=password,
            client_key=auth.client_key(request),
        )
        if status == 429:
            response = page(
                request,
                "login.html",
                {"error": "Too many login attempts. Try again later."},
                session,
                status_code=429,
            )
            response.headers["Retry-After"] = "900"
            return response
        if logged_in is None:
            return page(
                request,
                "login.html",
                {"error": "Invalid username or password."},
                session,
                status_code=401,
            )
        background = (
            BackgroundTask(application.refresh_readiness)
            if application.begin_readiness_refresh()
            else None
        )
        response = RedirectResponse("/", status_code=303, background=background)
        auth.set_cookie(response, logged_in, request)
        return response

    @router.post("/logout")
    async def logout(request: Request, csrf_token: str = Form("")) -> Response:
        session = auth.require_post(request, csrf_token)
        if session is None:
            return forbidden()
        auth.logout(session)
        response = RedirectResponse("/login", status_code=303)
        auth.clear_cookie(response, request)
        return response

    @router.get("/", response_class=HTMLResponse)
    async def home(request: Request) -> Response:
        session = authenticated(request)
        if session is None:
            return login_redirect()
        status = await application.status()
        return page(request, "status.html", {"status": status}, session)

    @router.get("/readiness", response_class=HTMLResponse)
    async def readiness(request: Request) -> Response:
        if authenticated(request) is None:
            return login_redirect()
        status = await application.status()
        return templates.TemplateResponse(
            request=request,
            name="readiness.html",
            context={"status": status},
        )

    @router.get("/notifications", response_class=HTMLResponse)
    async def notifications(request: Request) -> Response:
        session = authenticated(request)
        if session is None:
            return login_redirect()
        return page(request, "notifications.html", notification_context(), session)

    @router.post("/notifications", response_class=HTMLResponse)
    async def save_notifications(request: Request) -> Response:
        form = await request.form()
        csrf_token = form.get("csrf_token")
        session = auth.require_post(
            request, csrf_token if isinstance(csrf_token, str) else ""
        )
        if session is None:
            return forbidden()

        try:
            application.save_notification_settings(_parse_notification_form(form))
        except ValidationError as exc:
            return page(
                request,
                "notifications.html",
                {**notification_context(form), "field_errors": _notification_field_errors(exc, form)},
                session,
                status_code=422,
            )
        except RuntimeError:
            return page(
                request,
                "error.html",
                {"message": "Notification settings could not be saved. Try again."},
                session,
                status_code=503,
            )
        return page(
            request,
            "notifications.html",
            {**notification_context(), "message": "Notification settings saved."},
            session,
        )

    @router.get("/onboarding", response_class=HTMLResponse)
    async def onboarding(request: Request) -> Response:
        session = authenticated(request)
        if session is None:
            return login_redirect()
        return RedirectResponse("/accounts", status_code=303)

    @router.post("/onboarding/save", response_class=HTMLResponse)
    @router.post("/accounts/save", response_class=HTMLResponse)
    async def save_accounts(request: Request, csrf_token: str = Form("")) -> Response:
        session = auth.require_post(request, csrf_token)
        if session is None:
            return forbidden()
        submission = await submitted_accounts(request)
        submitted_editable_ids = submission.editable_account_ids or frozenset(
            row.account_id for row in submission.rows
        )
        if submission.field_errors:
            return page(
                request,
                "accounts.html",
                account_context(
                    error="Correct the highlighted account fields and submit again.",
                    rows_override=submission.rows,
                    editable_account_ids=submitted_editable_ids,
                    field_errors=submission.field_errors,
                    error_summary=submission.error_summary,
                ),
                session,
                status_code=422,
            )
        try:
            result = await application.replace_accounts(submission.accounts)
        except (ValueError, ValidationError) as exc:
            field_errors: dict[str, dict[str, str]] = {}
            message = str(exc)
            relevant_field = None
            if "Strategy" in message or "strategy" in message:
                relevant_field = "strategy_name"
            elif "Replacement Set" in message or "replacement_set" in message:
                relevant_field = "replacement_set"
            elif "Discover managed" in message or "Account" in message:
                relevant_field = "account_id"
            if relevant_field is not None:
                for row in submission.rows:
                    field_errors.setdefault(row.account_id, {})[relevant_field] = message
            return page(
                request,
                "accounts.html",
                account_context(
                    error=message,
                    rows_override=submission.rows,
                    editable_account_ids=submitted_editable_ids,
                    field_errors=field_errors,
                    error_summary=(message,),
                ),
                session,
                status_code=422,
            )
        return page(
            request,
            "accounts.html",
            account_context(
                error=result.degraded_error,
                message="Accounts saved.",
            ),
            session,
        )

    @router.post("/onboarding/preview")
    async def preview_onboarding(
        request: Request,
        csrf_token: str = Form(""),
        request_token: str = Form(""),
    ) -> Response:
        session = auth.require_post(request, csrf_token)
        if session is None:
            return forbidden()
        try:
            receipt = application.preview_all(request_token)
        except OutstandingWorkError as exc:
            return work_conflict(request, session, exc)
        except (ValueError, StateError) as exc:
            return page(request, "error.html", {"message": str(exc)}, session, status_code=409)
        except Exception:
            return page(
                request,
                "error.html",
                {"message": "The preview could not be started. Try again."},
                session,
                status_code=409,
            )
        return page(
            request,
            "accounts.html",
            account_context(
                message=(
                    f"Preview requested for {len(receipt.items)} account"
                    f"{'' if len(receipt.items) == 1 else 's'}."
                ),
                message_title="Preview requested",
            ),
            session,
        )

    @router.post("/onboarding/finish")
    async def finish_onboarding(
        request: Request,
        csrf_token: str = Form(""),
        request_token: str = Form(""),
        live_acknowledgement: Optional[str] = Form(None),
    ) -> Response:
        session = auth.require_post(request, csrf_token)
        if session is None:
            return forbidden()
        if (
            application.settings.trading_mode == "live"
            and live_acknowledgement != "on"
        ):
            return page(
                request,
                "error.html",
                {
                    "message": (
                        "Finishing live setup requires the explicit "
                        "order-placement acknowledgement shown with the account actions "
                        "and execution times."
                    )
                },
                session,
                status_code=422,
            )
        try:
            initialization = application.finish_onboarding(request_token)
        except OutstandingWorkError as exc:
            return work_conflict(request, session, exc)
        except (ValueError, StateError) as exc:
            return page(request, "error.html", {"message": str(exc)}, session, status_code=409)
        except Exception:
            return page(
                request,
                "error.html",
                {"message": "Setup could not be completed. Try again."},
                session,
                status_code=409,
            )
        return page(
            request,
            "accounts.html",
            account_context(
                message=(
                    "Setup complete. Initial rebalance requested for "
                    f"{len(initialization.receipt.items)} account"
                    f"{'' if len(initialization.receipt.items) == 1 else 's'}."
                ),
                message_title="Setup complete",
            ),
            session,
        )

    @router.get("/accounts", response_class=HTMLResponse)
    async def accounts(request: Request) -> Response:
        session = authenticated(request)
        if session is None:
            return login_redirect()
        return page(
            request,
            "accounts.html",
            account_context(),
            session,
        )

    @router.get("/accounts/add", response_class=HTMLResponse)
    async def add_accounts(request: Request) -> Response:
        session = authenticated(request)
        if session is None:
            return login_redirect()
        availability = application.account_add_availability()
        discovery = application.login_discovery()
        if not availability.enabled or discovery is None:
            return RedirectResponse("/accounts", status_code=303)
        return page(
            request,
            "accounts.html",
            account_context(discovery=discovery),
            session,
        )

    @router.get("/accounts/add-action", response_class=HTMLResponse)
    async def account_add_action(request: Request) -> Response:
        if authenticated(request) is None:
            return login_redirect()
        return templates.TemplateResponse(
            request=request,
            name="account_add_action.html",
            context={"account_add": application.account_add_availability()},
        )

    @router.get("/accounts/{account_id}/edit", response_class=HTMLResponse)
    async def edit_account(request: Request, account_id: str) -> Response:
        session = authenticated(request)
        if session is None:
            return login_redirect()
        if not any(
            account.account_id == account_id for account in application.list_accounts()
        ):
            return HTMLResponse("Not found.", status_code=404)
        try:
            await application.refresh_strategy_catalog()
        except ReadinessError:
            pass
        return page(
            request,
            "accounts.html",
            account_context(editable_account_ids=frozenset({account_id})),
            session,
        )

    @router.get("/accounts/{account_id}/view", response_class=HTMLResponse)
    async def account_view(request: Request, account_id: str) -> Response:
        session = authenticated(request)
        if session is None:
            return login_redirect()
        account = application.account(account_id)
        if account is None:
            return HTMLResponse("Not found.", status_code=404)
        return page(
            request,
            "account_view.html",
            {
                "account": account,
                "history": application.account_history_preview(account_id),
            },
            session,
        )

    @router.get("/accounts/{account_id}/activity", response_class=HTMLResponse)
    async def account_activity(
        request: Request, account_id: str, page_number: str = Query("1", alias="page")
    ) -> Response:
        session = authenticated(request)
        if session is None:
            return login_redirect()
        account = application.account(account_id)
        if account is None:
            return HTMLResponse("Not found.", status_code=404)
        current = _page_number(page_number)
        return page(
            request,
            "account_activity.html",
            {
                "account": account,
                "view": application.account_activity_page(account_id, page=current),
                "page_number": current,
            },
            session,
        )

    @router.get("/accounts/{account_id}/runs", response_class=HTMLResponse)
    async def account_runs(
        request: Request, account_id: str, page_number: str = Query("1", alias="page")
    ) -> Response:
        session = authenticated(request)
        if session is None:
            return login_redirect()
        account = application.account(account_id)
        if account is None:
            return HTMLResponse("Not found.", status_code=404)
        current = _page_number(page_number)
        return page(
            request,
            "account_runs.html",
            {
                "account": account,
                "view": application.account_run_page(account_id, page=current),
                "page_number": current,
            },
            session,
        )

    @router.get("/accounts/{account_id}/remove", response_class=HTMLResponse)
    async def remove_account_confirmation(request: Request, account_id: str) -> Response:
        session = authenticated(request)
        if session is None:
            return login_redirect()
        account = next(
            (
                configured
                for configured in application.list_accounts()
                if configured.account_id == account_id
            ),
            None,
        )
        if account is None:
            return HTMLResponse("Not found.", status_code=404)
        return page(
            request,
            "account_remove.html",
            {"account": account, "error": None},
            session,
        )

    @router.post("/accounts/{account_id}/remove", response_class=HTMLResponse)
    async def remove_account(
        request: Request, account_id: str, csrf_token: str = Form("")
    ) -> Response:
        session = auth.require_post(request, csrf_token)
        if session is None:
            return forbidden()
        accounts = application.list_accounts()
        account = next(
            (configured for configured in accounts if configured.account_id == account_id),
            None,
        )
        if account is None:
            return HTMLResponse("Not found.", status_code=404)
        try:
            result = await application.replace_accounts(
                [configured for configured in accounts if configured.account_id != account_id]
            )
        except (ValueError, ValidationError, StateError) as exc:
            return page(
                request,
                "account_remove.html",
                {"account": account, "error": str(exc)},
                session,
                status_code=422,
            )
        except Exception:
            return page(
                request,
                "account_remove.html",
                {
                    "account": account,
                    "error": "The account could not be removed. Try again.",
                },
                session,
                status_code=422,
            )
        return page(
            request,
            "accounts.html",
            account_context(
                error=result.degraded_error,
                message=f"Account {account_id} removed.",
            ),
            session,
        )

    @router.post("/accounts/import", response_class=HTMLResponse)
    async def import_accounts(
        request: Request,
        csrf_token: str = Form(""),
        file: UploadFile = None,
    ) -> Response:
        session = auth.require_post(request, csrf_token)
        if session is None:
            return forbidden()
        try:
            if file is None:
                raise ValueError("Choose an account YAML file.")
            document = (await file.read(1_000_001)).decode("utf-8")
            if len(document.encode("utf-8")) > 1_000_000:
                raise ValueError("Account import is too large.")
            await application.import_accounts(document)
        except (ValueError, ValidationError) as exc:
            return page(
                request,
                "accounts.html",
                account_context(error=str(exc)),
                session,
                status_code=422,
            )
        except Exception:
            return page(
                request,
                "accounts.html",
                {
                    **account_context(),
                    "error": "Account import could not be completed. Check the document and try again.",
                },
                session,
                status_code=422,
            )
        return RedirectResponse("/accounts", status_code=303)

    @router.get("/accounts/export")
    async def export_accounts(request: Request) -> Response:
        if authenticated(request) is None:
            return login_redirect()
        return PlainTextResponse(
            application.export_accounts(),
            media_type="application/yaml",
            headers={"Content-Disposition": 'attachment; filename="accounts.yaml"'},
        )

    async def confirmation(
        request: Request,
        account_id: str,
        action: WorkAction,
        schedule: bool,
    ) -> Response:
        session = authenticated(request)
        if session is None:
            return login_redirect()
        try:
            confirmation = application.work_confirmation(
                account_id,
                action,
                schedule_next_open=schedule,
            )
        except ValueError:
            return HTMLResponse("Not found.", status_code=404)
        except RuntimeError as exc:
            return page(
                request,
                "error.html",
                {"message": str(exc)},
                session,
                status_code=503,
            )
        return page(
            request,
            "confirm.html",
            {
                "confirmation": confirmation,
                "request_token": secrets.token_urlsafe(32),
            },
            session,
        )

    @router.get("/accounts/{account_id}/preview", response_class=HTMLResponse)
    async def preview_confirm(request: Request, account_id: str) -> Response:
        return await confirmation(request, account_id, WorkAction.PREVIEW, False)

    @router.get("/accounts/{account_id}/rebalance", response_class=HTMLResponse)
    async def rebalance_confirm(request: Request, account_id: str) -> Response:
        return await confirmation(request, account_id, WorkAction.REBALANCE, False)

    @router.get("/accounts/{account_id}/schedule", response_class=HTMLResponse)
    async def schedule_confirm(request: Request, account_id: str) -> Response:
        return await confirmation(request, account_id, WorkAction.REBALANCE, True)

    async def submit_account_action(
        request: Request,
        account_id: str,
        action: WorkAction,
        schedule: bool,
        csrf_token: str,
        request_token: str,
        live_acknowledgement: Optional[str],
    ) -> Response:
        session = auth.require_post(request, csrf_token)
        if session is None:
            return forbidden()
        if (
            application.settings.trading_mode == "live"
            and action == WorkAction.REBALANCE
            and live_acknowledgement != "on"
        ):
            return page(
                request,
                "error.html",
                {"message": "Select the order-placement acknowledgement before continuing."},
                session,
                status_code=422,
            )
        try:
            creation = application.submit_work(
                account_id,
                action,
                request_token,
                schedule_next_open=schedule,
            )
        except UnknownAccountError:
            return HTMLResponse("Not found.", status_code=404)
        except OutstandingWorkError as exc:
            return work_conflict(request, session, exc)
        except (ValueError, RuntimeError) as exc:
            return page(request, "error.html", {"message": str(exc)}, session, status_code=422)
        return RedirectResponse(f"/work/{creation.item.work_id}", status_code=303)

    @router.post("/accounts/{account_id}/preview")
    async def preview_submit(
        request: Request, account_id: str, csrf_token: str = Form(""), request_token: str = Form("")
    ) -> Response:
        return await submit_account_action(
            request, account_id, WorkAction.PREVIEW, False, csrf_token, request_token, None
        )

    @router.post("/accounts/{account_id}/rebalance")
    async def rebalance_submit(
        request: Request,
        account_id: str,
        csrf_token: str = Form(""),
        request_token: str = Form(""),
        live_acknowledgement: Optional[str] = Form(None),
    ) -> Response:
        return await submit_account_action(
            request, account_id, WorkAction.REBALANCE, False, csrf_token,
            request_token, live_acknowledgement
        )

    @router.post("/accounts/{account_id}/schedule")
    async def schedule_submit(
        request: Request,
        account_id: str,
        csrf_token: str = Form(""),
        request_token: str = Form(""),
        live_acknowledgement: Optional[str] = Form(None),
    ) -> Response:
        return await submit_account_action(
            request, account_id, WorkAction.REBALANCE, True, csrf_token,
            request_token, live_acknowledgement
        )

    @router.get("/work/{work_id}", response_class=HTMLResponse)
    async def work_detail(request: Request, work_id: str) -> Response:
        session = authenticated(request)
        if session is None:
            return login_redirect()
        item = application.get_work(work_id)
        if item is None:
            return HTMLResponse("Not found.", status_code=404)
        linked = application.get_run(item.run_id) if item.run_id else None
        account = application.account(item.account_id)
        return page(
            request,
            "work_detail.html",
            {
                "item": item,
                "run": linked,
                "back_href": (
                    f"/accounts/{item.account_id}/view" if account is not None else "/accounts"
                ),
                "back_label": "Back to account" if account is not None else "Back to accounts",
            },
            session,
        )

    @router.post("/work/{work_id}/cancel")
    async def cancel_work(
        request: Request, work_id: str, csrf_token: str = Form("")
    ) -> Response:
        session = auth.require_post(request, csrf_token)
        if session is None:
            return forbidden()
        item = application.cancel_work(work_id)
        if item is None:
            return HTMLResponse("Not found or no longer pending.", status_code=404)
        return RedirectResponse(f"/work/{work_id}", status_code=303)

    @router.get("/runs/{run_id}", response_class=HTMLResponse)
    async def run_detail(request: Request, run_id: str) -> Response:
        session = authenticated(request)
        if session is None:
            return login_redirect()
        run = application.get_run(run_id)
        if run is None:
            return HTMLResponse("Not found.", status_code=404)
        account = application.account(run.account_id)
        account_card_available = account is not None and account.type == run.trading_mode
        return page(
            request,
            "run_detail.html",
            {
                "view": build_run_detail_view(run),
                "work_id": application.get_run_work_id(run),
                "account_card_available": account_card_available,
                "back_href": (
                    f"/accounts/{run.account_id}/view" if account is not None else "/accounts"
                ),
                "back_label": "Back to account" if account is not None else "Back to accounts",
            },
            session,
        )

    return router
