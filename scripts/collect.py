# ... existing code ...
HEADERS = {
    "User-Agent": "PanelWatch-Agent/2.0 (+https://github.com/tamas-szijarto/panelwatch)"
}

EXTRACTOR_MODEL = os.getenv("GEMINI_EXTRACTOR_MODEL", "gemini-3.5-flash-lite")
ANALYST_MODEL = os.getenv("GEMINI_ANALYST_MODEL", "gemini-3-flash")


def generate_with_fallback(client: genai.Client, primary_model: str, fallback_model: str, **kwargs):
    """Calls primary Gemini model and automatically falls back if unavailable or rate-limited."""
    try:
        return client.models.generate_content(model=primary_model, **kwargs)
    except Exception as exc:
        err_msg = str(exc)
        if primary_model != fallback_model and ("404" in err_msg or "NOT_FOUND" in err_msg or "429" in err_msg):
            print(f"  [Model Fallback] {primary_model} -> {fallback_model} ({err_msg[:80]}...)")
            return client.models.generate_content(model=fallback_model, **kwargs)
        raise


class PageParser(HTMLParser):
# ... existing code ...
SOLICITATION TEXT:
{clean_text[:45000]}
\"\"\"
    response = generate_with_fallback(
        client,
        primary_model=EXTRACTOR_MODEL,
        fallback_model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=PublisherSolicitationBatch,
            temperature=0.1,
        ),
    )
    batch = PublisherSolicitationBatch.model_validate_json(response.text)
# ... existing code ...
4. first_appearance_verified: Short Hungarian summary of any confirmed 1st appearance or key milestone.
5. analyst_notes_hu: Concise, objective 2-3 sentence analysis in Hungarian explaining the hype/investment thesis and noting that human verification before purchase is advised.
\"\"\"
    grounded_resp = generate_with_fallback(
        client,
        primary_model=ANALYST_MODEL,
        fallback_model=EXTRACTOR_MODEL,
        contents=research_prompt,
        config=types.GenerateContentConfig(
            tools=[{"google_search": {}}],
            temperature=0.2,
        ),
    )

    struct_resp = generate_with_fallback(
        client,
        primary_model=EXTRACTOR_MODEL,
        fallback_model="gemini-3.5-flash-lite",
        contents=f"Convert this comic market evaluation into the required JSON structure:\n\n{grounded_resp.text}",
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=HypeEvaluation,
            temperature=0.0,
        ),
    )
    return HypeEvaluation.model_validate_json(struct_resp.text)
# ... existing code ...