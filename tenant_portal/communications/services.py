"""SMS and WhatsApp communication boundary.

All application code should import outbound customer messaging from this
module. Provider implementations remain compatible with the previous payment
service while they are progressively extracted without changing behaviour.
"""

from tenant_portal.payments.providers import (
    apiwap_config,
    check_dns,
    normalize_kenyan_whatsapp_number,
    normalize_kenyan_whatsapp_number_plain,
    platform_notification_settings,
    send_slek_whatsapp_message,
    send_sms_message,
    send_whatsapp_message,
    slek_config,
    whatsapp_enabled,
)

__all__ = [
    "apiwap_config",
    "check_dns",
    "normalize_kenyan_whatsapp_number",
    "normalize_kenyan_whatsapp_number_plain",
    "platform_notification_settings",
    "send_slek_whatsapp_message",
    "send_sms_message",
    "send_whatsapp_message",
    "slek_config",
    "whatsapp_enabled",
]
