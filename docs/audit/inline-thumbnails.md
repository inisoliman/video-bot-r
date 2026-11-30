# مراجعة نتائج البحث Inline: النوع والصور المصغّرة

**النطاق:** إصلاح محدود لمسار نتائج البحث Inline في `handlers/inline_handlers.py`. لم تُنفّذ قاعدة بيانات أو تيليجرام حية، ولم تُنفّذ أو تُستعاد `docs/backup.sql`، ولم تُسجّل صفوف خاصة أو معرّفات ملفات.

## السبب المؤكد

كان المعالج:

- يبني صنفاً مخصصاً يضيف `thumbnail_file_id` إلى `InlineQueryResultCachedDocument`، مع أن العقد الرسمي لهذا النوع لا يقبل حقل مصغّرة.
- يفرض `document` على كل السجلات، حتى عندما يشير `content_type` إلى فيديو.
- يبني caption مع `parse_mode='HTML'` من نص غير مهيّأ، وقد يقطع HTML أو كيانات عند حدّ الطول.
- يمرّر offset سالباً أو ضخماً إلى الاستعلام.
- يخلط فشل قاعدة البيانات (المسار كان يعيد `[]`) مع صفحة نتائج فارغة.
- يبتلع أخطاء `answer_inline_query` دون fallback محدود.

## السلوك بعد الإصلاح

- `content_type=VIDEO` (غير حساس لحالة الأحرف) ينتج `InlineQueryResultCachedVideo` باستخدام `video_file_id` نفسه. لذلك تستخدم تيليجرام المعاينة الأصلية للفيديو.
- `content_type=DOCUMENT` أو النوع المجهول ينتج `InlineQueryResultCachedDocument` باستخدام `document_file_id`.
- لا يُرسل `thumbnail_file_id` في أي من النوعين.
- إذا رفض Telegram طلب الفيديو صراحةً بالخطأ `VIDEO_CONTENT_TYPE_INVALID`، يعيد المعالج بناء الصفحة نفسها كـdocuments مرة واحدة فقط، مع إبقاء `next_offset` نفسه. لا يحدث fallback على timeout أو network error أو 429.
- رفض HTTP 400 المؤكد غير المتعلق بنوع الفيديو، أو رفض fallback نفسه، ينتج Article خطأ واحداً واضحاً بلا محاولة وسائط إضافية. إذا فشل إرسال Article الخطأ، يُسجّل نوع الاستثناء فقط ولا تُعاد الاستجابة.
- أخطاء الشبكة و`ApiHTTPException` و`requests.ConnectionError/Timeout` و`TimeoutError` و`OSError` لا تعيد الإجابة، لأن نتيجة الطلب قد تكون غامضة. كما لا يعيد fallback عند 429 أو خطأ HTTP 5xx.
- caption يُبنى كنص عادي محدود بـ1024 محرفاً ثم يمرّ عبر `html.escape`؛ لا تُقطع كيانات HTML. يحتفظ العنوان وأرقام التقييم والمشاهدات والتصنيف متى بقيت ضمن الحد.
- offset السالب يصير `0`، والـoffset غير المعقول يُحدّ إلى `1000000`، والنتائج لا تتجاوز 25.
- `search_videos_for_inline` صار يستخدم `execute_query_strict` الموجود أصلاً، ولذلك يبقى فشل القاعدة مختلفاً عن `[]` دون تغيير واجهة الدالة العامة.
- اختيار النتيجة ما زال يعني تسليم الملف الأصلي مباشرةً إلى المحادثة المختارة؛ لم يُستبدل ذلك بـArticle أو deep link.

## المراجع الرسمية

- [InlineQueryResultCachedDocument](https://core.telegram.org/bots/api#inlinequeryresultcacheddocument)
- [InlineQueryResultCachedVideo](https://core.telegram.org/bots/api#inlinequeryresultcachedvideo)
- [InlineQueryResultArticle](https://core.telegram.org/bots/api#inlinequeryresultarticle)
- [InlineQueryResultDocument](https://core.telegram.org/bots/api#inlinequeryresultdocument)

العقد المثبت محلياً هو `pyTelegramBotAPI 4.37.1`: `InlineQueryResultCachedDocument` لا يقبل `thumbnail_file_id`، و`InlineQueryResultCachedVideo` لا يقبل `thumbnail_file_id` بل `video_file_id`.

## حدود التحقق

الاختبارات أوفلاين وتستخدم كائنات TeleBot حقيقية وpayload حقيقياً، لكنها لا تُثبت قبول Telegram حياً لـ`file_id` معين ولا تُظهر لقطة عميل. لذلك لا يصح ادعاء أن كل سجل وثيقة محفوظ اكتسب أيقونة فيديو، ولا يصح ادعاء أن جميع السجلات تستخدم الأيقونات نفسها. كما أن تحليل `docs/backup.sql` ليس مطلوباً لهذا الإصلاح، ولم تُستخرج منه إحصاءات.

**المراجعة الكاملة للبوت ما زالت معلّقة.** هذا الإصلاح يغطي مسار نتائج Inline فقط.
