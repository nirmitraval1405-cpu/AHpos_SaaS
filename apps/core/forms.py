from django import forms

INPUT = ("w-full rounded-xl border border-slate-200 bg-white px-3.5 py-2.5 text-sm "
         "placeholder-slate-400 focus:border-brand-500 focus:outline-none "
         "focus:ring-2 focus:ring-brand-500/20")
CHECKBOX = "h-4 w-4 rounded border-slate-300 text-brand-600 focus:ring-brand-500"


class TailwindFormMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            css = CHECKBOX if isinstance(field.widget, forms.CheckboxInput) else INPUT
            field.widget.attrs.setdefault("class", css)