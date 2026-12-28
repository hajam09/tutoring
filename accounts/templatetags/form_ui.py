from django import forms
from django import template

register = template.Library()


@register.simple_tag
def render_field(bound_field):
    widget = bound_field.field.widget
    classes = widget.attrs.get("class", "").split()
    if getattr(widget, "allow_multiple_selected", False):
        classes = [
            css_class
            for css_class in classes
            if css_class not in {"form-control", "form-select", "form-check-input"}
        ]
        classes.append("form-check-input")
    elif isinstance(widget, forms.CheckboxInput):
        classes.append("form-check-input")
    elif isinstance(widget, (forms.Select, forms.SelectMultiple)):
        classes = [css_class for css_class in classes if css_class != "form-control"]
        classes.append("form-select")
    elif not isinstance(widget, forms.HiddenInput):
        classes.append("form-control")

    attrs = {"class": " ".join(dict.fromkeys(classes))} if classes else {}
    described_by = []
    if bound_field.help_text:
        described_by.append(f"{bound_field.auto_id}_help")
    if bound_field.errors:
        attrs["aria-invalid"] = "true"
        described_by.append(f"{bound_field.auto_id}_errors")
    if described_by:
        attrs["aria-describedby"] = " ".join(described_by)
    return bound_field.as_widget(attrs=attrs)
