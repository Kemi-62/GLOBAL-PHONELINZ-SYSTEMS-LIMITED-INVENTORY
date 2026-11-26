from django import template
register = template.Library()


@register.filter
def void_state(sale):
    """'PENDING' if a delete request is waiting, 'REJECTED' if the last one was declined, else ''."""
    from core.models import MultiChoiceVoidRequest
    last = MultiChoiceVoidRequest.objects.filter(sale_id=sale.id).order_by("-id").first()
    if last and last.status in ("PENDING", "REJECTED"):
        return last.status
    return ""
