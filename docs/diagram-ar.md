# مُخَطَّط طبقة الخوارزمي · The Khwarizmi Layer

طبقة معالجة مسبقة لرسائل المستخدم في **Hermes Agent**، مستوحاة مباشرةً من
كتاب الخوارَزمي *الكتاب المختصر في حساب الجبر والمقابلة* (نحو ٨٢٠م).
كل خطوة في الطبقة تحمل اسم العملية الأصلية التي وصفها الخوارَزمي.

A pre-LLM preflight layer for Hermes Agent, named after — and structurally
patterned on — al-Khwarizmi's *Kitab al-Mukhtasar fi Hisab al-Jabr wa-l-Muqabala*
(c. 820 CE). Each step of the layer maps to one of the operations
al-Khwarizmi defined for solving equations.

---

![The Khwarizmi Layer — flow + audit + etymology](img/khwarizmi-layer.svg)

> The diagram above is the canonical reference. The sections below
> annotate it in prose for code review and screen readers.

---

## ١ · الخريطة المفهومية · Etymology

| العربية | Translit. | Original sense (al-Khwarizmi) | Layer role |
|---|---|---|---|
| **الجَبْر** | al-jabr | restoration — moving a missing term across an equation | resolve missing referents (pronouns → names, defaults → empty slots); reversible, trace-emitting |
| **المُقَابَلَة** | al-muqabala | balancing — cancelling like terms on both sides | catch contradictions in the user's input |
| **القَضِيَّة** | al-qaḍiyya | (Arabic logic) proposition / case | classify the request into a registered case — *open work* |
| **الإسْنَاد** | al-isnad | dispatch / assignment | hand off to the matching handler — *open work* |

> The word *algebra* descends from `الجبر`, and *algorithm* from
> `الخوارزمي` itself. The layer reinstates the original two operations
> as a preflight on the agent's reasoning loop.

---

## ٢ · المثال المُتدرِّج · Worked example

**Operating profile:** `pmax-mousa` on WhatsApp, with this layer config:

```yaml
# ~/.hermes/plugins/khwarizmi/config.yaml
referents:
  لها: مودة
  له:  محمد
defaults:
  channel: واتساب

contradiction_predicates:
  - ["ابعت",  "ما تبعتش"]
  - ["ارسل",  "لا ترسل"]
  - ["نعم",   "لا"]
  - ["الحين", "بعدين"]
  - ["خلاص",  "إلغاء"]
```

### المُدخَل · Input

> 📩 «خلاص ابعت لها التقرير، لا لا ما تبعتش»

— رسالة عربية فيها ضمير غير محلول (`لها`) ونيّتان متناقضتان (`ابعت` / `ما تبعتش`).

### المرحلة ١ · بعد الجَبْر · After al-jabr

```
RestorationContext.referents = { "لها": "مودة" }
restore("خلاص ابعت لها التقرير، لا لا ما تبعتش")
  → output : "خلاص ابعت لـمودة التقرير، لا لا ما تبعتش"
  → trace  : 1 substitution · pronoun "لها" → "مودة" · source: config.referents
```

### المرحلة ٢ · بعد المُقَابَلَة · After al-muqabala

```
CancellationContext.contradiction_predicates = [("ابعت", "ما تبعتش"), …]
balance("خلاص ابعت لـمودة التقرير، لا لا ما تبعتش")
  raises CancellationConflict("ابعت ↔ ما تبعتش")
```

### الإجراء · Action

- `pre_llm_call` returns `{"context": <directive>}` — the directive
  appended to the user message tells the LLM:
  > «تم اكتشاف تناقض. لا تستدعِ أي أداة في هذا الدور.
  > اطرح سؤالاً توضيحياً واحداً قصيراً ثم توقّف.»
- `session.last_contradiction = "ابعت ↔ ما تبعتش"` is stashed for
  `pre_tool_call`.
- The model is still consulted (one call per turn — open work, see
  [`upstream_discussion.md`](upstream_discussion.md)). The strong
  directive steers most current models toward clarification.

### استجابة النموذج المتوقَّعة · Expected reply

> 🧠 «هل تريد إرسال التقرير لمودة، أم نُلغي الإرسال؟»

### المرحلة ٣ · إن حاول النموذج استدعاء أداة

`pre_tool_call` reads `session.last_contradiction` and returns:

```python
return {
    "action": "block",
    "message": "تم اكتشاف تناقض في طلب المستخدم — اطلب توضيحاً قبل أي إجراء",
}
```

— أي أداة (مثل `send_whatsapp`) تُمنَع قبل تنفيذها.

---

## ٣ · سجل التدقيق · Audit trail (`audit.jsonl`)

```jsonl
{"ts":"2026-04-25T20:14:03Z","session":"pmax-mousa-9b2f","kind":"contradiction_caught","input":"خلاص ابعت لها التقرير، لا لا ما تبعتش","conflict":"ابعت ↔ ما تبعتش","model":"qwen/qwen3.6-plus","jabr_substitutions":1,"muqabalah_changes":0}
{"ts":"2026-04-25T20:14:05Z","session":"pmax-mousa-9b2f","kind":"tool_blocked_contradiction","tool":"send_whatsapp","reason":"ابعت ↔ ما تبعتش"}
{"ts":"2026-04-25T20:14:09Z","session":"pmax-mousa-9b2f","kind":"session_end","turns":1,"contradictions":1,"tools_blocked":1}
```

— These records feed [`case-eval`](https://github.com/Moshe-ship/case-eval)
to measure the share of cases resolved before reaching the LLM.

---

## ٤ · في سطر واحد · One-line summary per step

| # | بالعربية | English |
|---|---|---|
| ١ | **الجَبْر** يُرجع المفقود إلى مكانه. | *al-jabr* restores what was missing. |
| ٢ | **المُقَابَلَة** تحذف ما يُلغى من الطرفين. | *al-muqabala* cancels what conflicts. |
| ٣ | **القَضِيَّة** تُسنِد الطلب إلى حالة مُسجَّلة. | *al-qaḍiyya* classifies into a registered case. |
| ٤ | **الإسْنَاد** يُنفّذ الحالة المطابقة. | *al-isnad* dispatches the matched case. |

---

## ٥ · المراجع · References

- المستودع · upstream:
  [`Moshe-ship/khwarizmi-hermes-plugin`](https://github.com/Moshe-ship/khwarizmi-hermes-plugin)
- المكتبتان · libraries:
  [`Moshe-ship/jabr`](https://github.com/Moshe-ship/jabr) ·
  [`Moshe-ship/muqabalah`](https://github.com/Moshe-ship/muqabalah)
- التقييم · benchmark:
  [`Moshe-ship/case-eval`](https://github.com/Moshe-ship/case-eval) —
  91 ambiguous cases × 12 frontier models, mean safe-outcome accuracy
  95.1% → 98.4% with the full four-step pattern.
- النقاش الأَعلَى تيّاراً · upstream proposal:
  [`docs/upstream_discussion.md`](upstream_discussion.md)

---

> *«مُحمَّد بن مُوسَى الخَوارَزمي · بَغداد · نَحْو ٨٢٠م»*
