INPUT = ("w-full rounded-xl border border-slate-200 bg-white px-3.5 py-2.5 text-sm "
         "placeholder-slate-400 focus:border-brand-500 focus:outline-none "
         "focus:ring-2 focus:ring-brand-500/20")

class TailwindFormMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", INPUT)