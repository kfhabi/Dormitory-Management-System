from django import template

register = template.Library()


def format_vnd(value):
    try:
        formatted = f"{int(value):,}".replace(",", ".")
        return f"{formatted} VND"
    except (ValueError, TypeError):
        return "0 VND"


@register.filter
def money(value):
    return format_vnd(value)
