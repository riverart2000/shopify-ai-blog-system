"""What the product's own words say about who it is for, without any API.

Grok writes the persona and every concept (prompting/grok.py). This module supplies the audience rule Grok is
held to (`infer_target_sex`, `audience_constraint`) and the persona used when Grok's contradicts the product.
"""

from __future__ import annotations

import re

from ..models import BlogContent, ClientPersona, Product

_MALE_AUDIENCE = re.compile(
    r"\b(?:men(?:'s|s)?|man|male|gentleman|gentlemen|boys?)\b",
    re.IGNORECASE,
)
_FEMALE_AUDIENCE = re.compile(
    r"\b(?:women(?:'s|s)?|woman|female|ladies|lady|girls?)\b",
    re.IGNORECASE,
)


def _exclusive_sex_signal(text: str) -> str:
    """Return a binding audience sex only when one side is unambiguous."""
    male = bool(_MALE_AUDIENCE.search(text or ""))
    female = bool(_FEMALE_AUDIENCE.search(text or ""))
    if male == female:
        return ""
    return "man" if male else "woman"


def infer_target_sex(product: Product, blog: BlogContent | None = None) -> str:
    """Infer audience sex by evidence priority, never by first keyword seen.

    Explicit wording in the product title/handle is binding. Lower-confidence
    product metadata and copy are considered only when higher-priority evidence
    is silent. Blog copy is deliberately last because it can discuss a broader
    audience than the product itself.
    """
    evidence_tiers = [
        f"{product.title} {product.handle}",
        " ".join([product.product_type or "", *product.tags]),
        product.description_text or "",
        blog.text if blog else "",
    ]
    for text in evidence_tiers:
        signal = _exclusive_sex_signal(text)
        if signal:
            return signal
    return ""


def audience_constraint(product: Product, blog: BlogContent | None = None) -> str:
    sex = infer_target_sex(product, blog)
    if sex:
        source = "men" if sex == "man" else "women"
        return (
            f"BINDING: explicit product evidence targets {source}. The persona sex "
            f"MUST be '{sex}', and every person depicted must match. Product-title "
            "audience wording overrides generic description or blog wording."
        )
    contextual = infer_fallback_persona_sex(product, blog)
    if contextual in ("man", "woman"):
        source = "men" if contextual == "man" else "women"
        return (
            f"BINDING PRIMARY COMMERCIAL AUDIENCE: the product's strongest use-case "
            f"signals target {source}. The single ideal persona MUST be a "
            f"'{contextual}'. This selects the primary marketing persona; it does "
            "not claim that other customers cannot use the product."
        )
    return (
        "No sex-specific primary audience was found. Choose a credible customer "
        "from product evidence without applying a universal gender default."
    )


def infer_fallback_persona_sex(
    product: Product, blog: BlogContent | None = None
) -> str:
    """Choose a fallback depiction without a universal female default.

    Explicit audience evidence remains authoritative. A small set of strong
    strength-sport signals provides a useful emergency fallback; everything
    else stays non-specific for Grok to resolve from the full evidence.
    """
    explicit = infer_target_sex(product, blog)
    if explicit:
        return explicit
    text = " ".join(
        [
            product.title,
            product.handle,
            product.product_type or "",
            " ".join(product.tags),
            product.description_text or "",
            blog.text if blog else "",
        ]
    ).lower()
    strength_signals = (
        "hand grip",
        "grip strength",
        "forearm",
        "powerlifting",
        "weightlifting",
        "bodybuilding",
        "muscle trainer",
        "strength trainer",
    )
    if any(signal in text for signal in strength_signals):
        return "man"
    return "person"


def fallback_persona(product: Product, blog: BlogContent) -> ClientPersona:
    """A broad adult persona built from the product's own words, for when Grok's contradicts the product."""
    text = f"{product.title} {product.description_text} {' '.join(product.tags)}".lower()
    if blog and blog.text:
        text += " " + blog.text.lower()

    # Product-title evidence is binding; broader copy cannot override it.
    sex = infer_fallback_persona_sex(product, blog)

    # Infer an age band from the concern.
    age = 38
    if "anti-aging" in text or "wrinkle" in text or "mature" in text:
        age = 50
    elif "teen" in text or "acne" in text:
        age = 22

    pain_point = ""
    for keyword, pp in (
        ("hair", "thinning hair and wanting to regrow fuller, healthier hair"),
        ("skin", "dull or ageing skin and wanting a visible glow"),
        ("pain", "everyday aches and wanting drug-free relief"),
        ("sleep", "poor sleep and wanting to feel rested"),
    ):
        if keyword in text:
            pain_point = pp
            break
    if not pain_point:
        pain_point = "looking for an easy, effective self-care upgrade"

    name = {"woman": "Sarah", "man": "David"}.get(sex, "Alex")
    explicit_audience = infer_target_sex(product, blog)
    if explicit_audience:
        rationale = (
            f"The product evidence explicitly targets "
            f"{'men' if explicit_audience == 'man' else 'women'}. The age and "
            "life stage are a broad adult estimate because no more specific "
            "customer evidence was available to the fallback generator."
        )
    else:
        rationale = (
            "This is a broad adult fallback persona based on the product's "
            "problem and benefits; no explicit audience signal was found."
        )
    return ClientPersona(
        name=name,
        age=age,
        sex=sex,
        race="Caucasian",
        ethnicity="mixed / broadly relatable",
        appearance=(
            "healthy, well-groomed, natural everyday look, warm genuine smile"
        ),
        occupation="busy professional",
        location="modern home",
        lifestyle="health-conscious, values convenient self-care",
        pain_point=pain_point,
        description=(
            f"A relatable {age}-year-old {sex} who is {pain_point}. "
            f"Health-conscious and drawn to premium, effective, easy-to-use products."
        ),
        rationale=rationale,
    )
