# custom_components/zeekr/config_flow.py
"""Config flow for Zeekr integration"""

import logging
import re
from typing import Any, Dict, Optional

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResult

from .const import DOMAIN, CONF_MOBILE, CONF_SMS_CODE

_LOGGER = logging.getLogger(__name__)

# Батч «С»: базовая валидация номера (цифры, опциональный +, пробелы/дефисы)
PHONE_RE = re.compile(r"^\+?[\d\s-]{10,18}$")

SMS_SCHEMA = vol.Schema({
    vol.Required(CONF_SMS_CODE): str,
    vol.Optional("resend", default=False): bool,
})


class ZeekrConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Config flow for Zeekr integration."""

    # Батч «С»: VERSION 2 — unique_id теперь по номеру телефона, а не «zeekr_main»
    VERSION = 2

    def __init__(self):
        """Initialize."""
        self.mobile = None
        self.auth = None
        self._reauth_entry: Optional[config_entries.ConfigEntry] = None

    async def async_migrate_entry(self, hass, entry) -> bool:
        """Миграция v1 -> v2: unique_id с константы «zeekr_main» на zeekr_<номер>."""
        if entry.version != 1:
            return True
        mobile = entry.data.get("mobile")
        if not mobile:
            _LOGGER.error("Миграция Zeekr невозможна: в entry нет mobile")
            return False
        hass.config_entries.async_update_entry(
            entry, unique_id=f"zeekr_{mobile}", version=2
        )
        _LOGGER.info("Конфигурация Zeekr мигрирована: unique_id=zeekr_%s", mobile)
        return True

    async def async_step_user(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Handle a flow initialized by the user."""
        if user_input is not None:
            mobile = user_input.get(CONF_MOBILE, "").strip()

            if not mobile or not PHONE_RE.match(mobile):
                return self.async_show_form(
                    step_id="user",
                    data_schema=vol.Schema({vol.Required(CONF_MOBILE): str}),
                    errors={"base": "invalid_phone"},
                )

            try:
                from .auth import ZeekrAuth

                auth = ZeekrAuth()

                def request_sms():
                    return auth.request_sms_code(mobile)

                success, msg = await self.hass.async_add_executor_job(request_sms)

                if success:
                    self.mobile = mobile
                    self.auth = auth
                    return await self.async_step_sms_code()
                else:
                    _LOGGER.error("Failed to send SMS: %s", msg)
                    return self.async_show_form(
                        step_id="user",
                        data_schema=vol.Schema({vol.Required(CONF_MOBILE): str}),
                        errors={"base": "cannot_send_sms"},
                    )
            except Exception as e:
                _LOGGER.error("Error: %s", e, exc_info=True)
                return self.async_show_form(
                    step_id="user",
                    data_schema=vol.Schema({vol.Required(CONF_MOBILE): str}),
                    errors={"base": "cannot_connect"},
                )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_MOBILE): str}),
        )

    # ---------- Батч «С»: повторная авторизация (токены протухли) ----------

    async def async_step_reauth(self, entry_data: Dict[str, Any]) -> FlowResult:
        """Запуск reauth из UI (когда coordinator поднял ConfigEntryAuthFailed)."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        self.mobile = entry_data.get("mobile") or (
            self._reauth_entry.data.get("mobile") if self._reauth_entry else None
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Подтверждение: отправить новое SMS на сохранённый номер."""
        if user_input is not None:
            try:
                from .auth import ZeekrAuth

                auth = ZeekrAuth()
                success, msg = await self.hass.async_add_executor_job(
                    auth.request_sms_code, self.mobile
                )
                if success:
                    self.auth = auth
                    return await self.async_step_sms_code()
                _LOGGER.error("Reauth SMS failed: %s", msg)
            except Exception as e:
                _LOGGER.error("Reauth error: %s", e, exc_info=True)
            return self.async_show_form(
                step_id="reauth_confirm",
                errors={"base": "cannot_send_sms"},
                description_placeholders={"mobile": self.mobile or ""},
            )

        return self.async_show_form(
            step_id="reauth_confirm",
            description_placeholders={"mobile": self.mobile or ""},
        )

    # ---------- SMS ----------

    async def async_step_sms_code(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Handle SMS code step."""
        if user_input is not None:
            sms_code = user_input.get(CONF_SMS_CODE, "").strip()
            resend = user_input.get("resend", False)

            # Повторная отправка SMS без ввода кода
            if resend and self.mobile and self.auth is not None:
                try:
                    success, _ = await self.hass.async_add_executor_job(
                        self.auth.request_sms_code, self.mobile
                    )
                    if not success:
                        return self.async_show_form(
                            step_id="sms_code",
                            data_schema=SMS_SCHEMA,
                            errors={"base": "cannot_send_sms"},
                        )
                except Exception as e:
                    _LOGGER.error("Resend SMS error: %s", e, exc_info=True)
                    return self.async_show_form(
                        step_id="sms_code",
                        data_schema=SMS_SCHEMA,
                        errors={"base": "cannot_connect"},
                    )
                return self.async_show_form(step_id="sms_code", data_schema=SMS_SCHEMA)

            if not sms_code:
                return self.async_show_form(
                    step_id="sms_code",
                    data_schema=SMS_SCHEMA,
                    errors={"base": "invalid_code"},
                )

            try:
                auth = self.auth
                mobile = self.mobile
                if auth is None or not mobile:
                    # Повторный вход в flow без пройденного шага телефона
                    return self.async_show_form(
                        step_id="user",
                        data_schema=vol.Schema({vol.Required(CONF_MOBILE): str}),
                        errors={"base": "cannot_connect"},
                    )

                # Step 1: SMS login
                def sms_login():
                    return auth.login_with_sms(mobile, sms_code)

                success, toc_tokens = await self.hass.async_add_executor_job(sms_login)

                if not success:
                    _LOGGER.error("SMS login failed")
                    return self.async_show_form(
                        step_id="sms_code",
                        data_schema=SMS_SCHEMA,
                        errors={"base": "invalid_auth"},
                    )

                jwt_token = toc_tokens.get("jwtToken")
                auth.mobile = mobile

                # Step 2: Get auth code
                def get_auth_code():
                    return auth.get_auth_code(jwt_token)

                success, auth_code = await self.hass.async_add_executor_job(get_auth_code)

                if not success or not auth_code:
                    _LOGGER.error("Failed to get auth code")
                    return self.async_show_form(
                        step_id="sms_code",
                        data_schema=SMS_SCHEMA,
                        errors={"base": "cannot_get_auth_code"},
                    )

                # Step 3: Login with auth code
                def auth_code_login():
                    return auth.login_with_auth_code(auth_code)

                success, secure_tokens = await self.hass.async_add_executor_job(
                    auth_code_login
                )

                if not success or not secure_tokens:
                    _LOGGER.error("Failed to get secure tokens")
                    return self.async_show_form(
                        step_id="sms_code",
                        data_schema=SMS_SCHEMA,
                        errors={"base": "cannot_get_secure_tokens"},
                    )

                _LOGGER.info("Authentication successful")

                entry_data = {
                    "mobile": mobile,
                    "accessToken": secure_tokens.get("accessToken"),
                    "refreshToken": secure_tokens.get("refreshToken"),
                    "userId": secure_tokens.get("userId"),
                    "clientId": secure_tokens.get("clientId"),
                    "device_id": secure_tokens.get("device_id"),
                }

                # Батч «С»: reauth — обновляем существующий entry, не создаём новый
                if self._reauth_entry is not None:
                    self.hass.config_entries.async_update_entry(
                        self._reauth_entry, data=entry_data
                    )
                    self.hass.async_create_task(
                        self.hass.config_entries.async_reload(self._reauth_entry.entry_id)
                    )
                    return self.async_abort(reason="reauth_successful")

                # Батч «С»: unique_id по номеру телефона, а не «zeekr_main»
                await self.async_set_unique_id(f"zeekr_{mobile}")
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=f"Zeekr {mobile}",
                    data=entry_data,
                )

            except Exception as e:
                _LOGGER.error("Error: %s", e, exc_info=True)
                return self.async_show_form(
                    step_id="sms_code",
                    data_schema=SMS_SCHEMA,
                    errors={"base": "cannot_connect"},
                )

        return self.async_show_form(
            step_id="sms_code",
            data_schema=SMS_SCHEMA,
        )
