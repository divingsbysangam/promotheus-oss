import requests

from .sources import SourceUnavailable


def create_response(api_key: str, payload: dict, *, timeout: int) -> dict:
    if not api_key:
        raise SourceUnavailable("Set OPENAI_API_KEY to use this feature.")

    try:
        response = requests.post(
            "https://api.openai.com/v1/responses",
            headers={"Authorization": f"Bearer {api_key}"},
            json={**payload, "store": False},
            allow_redirects=False,
            timeout=timeout,
        )
        response.raise_for_status()
        result = response.json()
    except requests.HTTPError as error:
        try:
            code = error.response.json().get("error", {}).get("code")
        except (ValueError, AttributeError):
            code = None
        if code == "insufficient_quota":
            raise SourceUnavailable("The OpenAI project has insufficient API quota.") from None
        raise SourceUnavailable(f"OpenAI returned HTTP {error.response.status_code}.") from None
    except (requests.RequestException, ValueError):
        raise SourceUnavailable("Could not reach OpenAI. Try again in a moment.") from None

    if not isinstance(result, dict) or result.get("status") != "completed":
        raise SourceUnavailable("OpenAI did not return a complete response. Try a shorter request.")
    return result


def output_text_parts(result: dict) -> list[dict]:
    return [
        part for item in result.get("output", []) if item.get("type") == "message"
        for part in item.get("content", []) if part.get("type") == "output_text"
    ]
