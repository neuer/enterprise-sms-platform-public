"""D132 v2 verify OTP hard variable-slot masking seam."""
import re
from app.services.masking import mask_phone_text
from app.services.pipeline.acceptance import PreparedContent, prepare_content

def render_otp(prefix: str, code: str, suffix: str, sign: str | None = None) -> PreparedContent:
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{4,8}", code):
        raise ValueError("OTP_FORMAT")
    value = prepare_content(
        category="verify",
        channel="api",
        rendered_content=prefix + code + suffix,
        sign_name=sign,
        verify_otp_mask=True,
    )
    display = mask_phone_text(prefix + ("*" * len(code)) + suffix)
    if code in display:
        raise ValueError("AMBIGUOUS_DISPLAY")
    return PreparedContent(value.send_content, display, value.segments)
