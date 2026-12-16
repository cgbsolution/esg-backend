"""The BRSR social and governance disclosure catalogue (WS6).

One table per BRSR question, laid out the way the BRSR format lays it out:
rows (a category of people, a kind of complaint), columns (male, female, a
benefit), and in each cell either a figure someone enters (``IN``) or one the
engine works out from others (``SUM``, ``PCT``, ``LTIFR``), or a pointer to a
figure entered in another table (``REF``: the "Total (A)" of a benefit table is
the headcount entered once in Section A).

Everything else is generated from this file, so a question is defined once:

* the metric catalogue (one annual company-wide metric per entered cell, plus
  the monthly site metrics the SafeOps360 feed fills),
* the collection forms (in English, Hindi, Kannada and Tamil),
* the engine's social results (``social.engine``) and their result codes,
* the BRSR disclosures and the tables they render, and the GRI cross-references.

Codes: an entered cell is ``S_<table>_<row>_<col>`` unless it reuses a metric
the ledger already had (headcount, POSH complaints, wages); a worked-out cell
is ``S_<table>_<row>_<col>`` as well, never entered.
"""

from __future__ import annotations

from dataclasses import dataclass, field

VERSION = "brsr-social-2026.1"
LANGS = ("en", "hi", "kn", "ta")
Tx = tuple[str, str, str, str]  # en, hi, kn, ta


# ── words ───────────────────────────────────────────────────────────────────
V: dict[str, Tx] = {
    # who
    "EP": ("Permanent employees", "स्थायी कर्मचारी", "ಕಾಯಂ ನೌಕರರು", "நிரந்தர ஊழியர்கள்"),
    "EO": ("Other than permanent employees", "स्थायी के अलावा अन्य कर्मचारी", "ಕಾಯಂ ಅಲ್ಲದ ನೌಕರರು", "நிரந்தரமல்லாத ஊழியர்கள்"),
    "WP": ("Permanent workers", "स्थायी श्रमिक", "ಕಾಯಂ ಕಾರ್ಮಿಕರು", "நிரந்தரத் தொழிலாளர்கள்"),
    "WO": ("Other than permanent workers", "स्थायी के अलावा अन्य श्रमिक", "ಕಾಯಂ ಅಲ್ಲದ ಕಾರ್ಮಿಕರು", "நிரந்தரமல்லாத தொழிலாளர்கள்"),
    "TE": ("Total employees", "कुल कर्मचारी", "ಒಟ್ಟು ನೌಕರರು", "மொத்த ஊழியர்கள்"),
    "TW": ("Total workers", "कुल श्रमिक", "ಒಟ್ಟು ಕಾರ್ಮಿಕರು", "மொத்தத் தொழிலாளர்கள்"),
    "EMP": ("Employees", "कर्मचारी", "ನೌಕರರು", "ஊழியர்கள்"),
    "WRK": ("Workers", "श्रमिक", "ಕಾರ್ಮಿಕರು", "தொழிலாளர்கள்"),
    "BOD": ("Board of Directors", "निदेशक मंडल", "ನಿರ್ದೇಶಕರ ಮಂಡಳಿ", "இயக்குநர்கள் குழு"),
    "KMP": ("Key Managerial Personnel", "प्रमुख प्रबंधकीय कार्मिक", "ಪ್ರಮುಖ ವ್ಯವಸ್ಥಾಪಕ ಸಿಬ್ಬಂದಿ", "முக்கிய நிர்வாகப் பணியாளர்கள்"),
    "DIR": ("Directors", "निदेशक", "ನಿರ್ದೇಶಕರು", "இயக்குநர்கள்"),
    "EMP_OTHER": ("Employees other than BoD and KMP", "निदेशक मंडल और KMP के अलावा कर्मचारी", "ಮಂಡಳಿ ಮತ್ತು KMP ಹೊರತುಪಡಿಸಿ ನೌಕರರು",
                  "இயக்குநர் குழு, KMP தவிர்த்த ஊழியர்கள்"),
    "M": ("Male", "पुरुष", "ಪುರುಷರು", "ஆண்"),
    "F": ("Female", "महिला", "ಮಹಿಳೆಯರು", "பெண்"),
    "T": ("Total", "कुल", "ಒಟ್ಟು", "மொத்தம்"),
    # column words
    "TOTAL_A": ("Total (A)", "कुल (A)", "ಒಟ್ಟು (A)", "மொத்தம் (A)"),
    "NO": ("Number", "संख्या", "ಸಂಖ್ಯೆ", "எண்ணிக்கை"),
    "PCT": ("%", "%", "%", "%"),
    "VALUE": ("Value", "मूल्य", "ಮೌಲ್ಯ", "மதிப்பு"),
    "YN": ("Yes / No", "हाँ / नहीं", "ಹೌದು / ಇಲ್ಲ", "ஆம் / இல்லை"),
    "FEMALES_B": ("No. of females (B)", "महिलाओं की संख्या (B)", "ಮಹಿಳೆಯರ ಸಂಖ್ಯೆ (B)", "பெண்களின் எண்ணிக்கை (B)"),
    "PCT_BA": ("% (B / A)", "% (B / A)", "% (B / A)", "% (B / A)"),
    "MALE_B": ("Male (B)", "पुरुष (B)", "ಪುರುಷರು (B)", "ஆண் (B)"),
    "FEMALE_C": ("Female (C)", "महिला (C)", "ಮಹಿಳೆಯರು (C)", "பெண் (C)"),
    "PCT_CA": ("% (C / A)", "% (C / A)", "% (C / A)", "% (C / A)"),
    "LEAVERS": ("Left during the year", "वर्ष के दौरान छोड़ा", "ವರ್ಷದಲ್ಲಿ ತೊರೆದವರು", "ஆண்டில் விலகியவர்கள்"),
    "TURNOVER": ("Turnover rate", "टर्नओवर दर", "ತೊರೆಯುವಿಕೆ ದರ", "விலகல் விகிதம்"),
    # benefits
    "HEALTH": ("Health insurance", "स्वास्थ्य बीमा", "ಆರೋಗ್ಯ ವಿಮೆ", "மருத்துவக் காப்பீடு"),
    "ACCIDENT": ("Accident insurance", "दुर्घटना बीमा", "ಅಪಘಾತ ವಿಮೆ", "விபத்துக் காப்பீடு"),
    "MATERNITY": ("Maternity benefits", "मातृत्व लाभ", "ಹೆರಿಗೆ ಸೌಲಭ್ಯ", "மகப்பேறு நலன்கள்"),
    "PATERNITY": ("Paternity benefits", "पितृत्व लाभ", "ಪಿತೃತ್ವ ಸೌಲಭ್ಯ", "தந்தைமை நலன்கள்"),
    "DAYCARE": ("Day care facilities", "डे-केयर सुविधा", "ಶಿಶುಪಾಲನಾ ಸೌಲಭ್ಯ", "குழந்தைக் காப்பக வசதி"),
    "PF": ("Provident Fund (PF)", "भविष्य निधि (PF)", "ಭವಿಷ್ಯ ನಿಧಿ (PF)", "வருங்கால வைப்பு நிதி (PF)"),
    "GRATUITY": ("Gratuity", "ग्रेच्युटी", "ಗ್ರಾಚ್ಯುಟಿ", "பணிக்கொடை"),
    "ESI": ("Employees' State Insurance (ESI)", "कर्मचारी राज्य बीमा (ESI)", "ನೌಕರರ ರಾಜ್ಯ ವಿಮೆ (ESI)", "ஊழியர் மாநிலக் காப்பீடு (ESI)"),
    "OTHERS": ("Others", "अन्य", "ಇತರೆ", "மற்றவை"),
    "EMP_COVERED": ("% of employees covered", "शामिल कर्मचारियों का %", "ಒಳಗೊಂಡ ನೌಕರರ %", "உள்ளடக்கப்பட்ட ஊழியர்கள் %"),
    "WRK_COVERED": ("% of workers covered", "शामिल श्रमिकों का %", "ಒಳಗೊಂಡ ಕಾರ್ಮಿಕರ %", "உள்ளடக்கப்பட்ட தொழிலாளர்கள் %"),
    "DEPOSITED": ("Deducted and deposited with the authority", "काटा गया और प्राधिकरण में जमा किया गया",
                  "ಕಡಿತಗೊಳಿಸಿ ಪ್ರಾಧಿಕಾರಕ್ಕೆ ಜಮಾ ಮಾಡಲಾಗಿದೆ", "பிடித்தம் செய்து அதிகாரியிடம் செலுத்தப்பட்டது"),
    # parental leave
    "TOOK": ("Took parental leave", "पैतृक अवकाश लिया", "ಪೋಷಕರ ರಜೆ ಪಡೆದವರು", "பெற்றோர் விடுப்பு எடுத்தவர்கள்"),
    "RETURNED": ("Returned to work", "काम पर लौटे", "ಕೆಲಸಕ್ಕೆ ಮರಳಿದವರು", "பணிக்குத் திரும்பியவர்கள்"),
    "KEPT": ("Still employed 12 months after returning", "लौटने के 12 महीने बाद भी कार्यरत", "ಮರಳಿದ 12 ತಿಂಗಳ ನಂತರವೂ ಉದ್ಯೋಗದಲ್ಲಿರುವವರು",
             "திரும்பிய 12 மாதங்களுக்குப் பிறகும் பணியில் உள்ளவர்கள்"),
    "RTW": ("Return to work rate", "काम पर वापसी दर", "ಕೆಲಸಕ್ಕೆ ಮರಳುವ ದರ", "பணிக்குத் திரும்பும் விகிதம்"),
    "RR": ("Retention rate", "प्रतिधारण दर", "ಉಳಿಸಿಕೊಳ್ಳುವ ದರ", "தக்கவைப்பு விகிதம்"),
    # training and reviews
    "HS": ("On health and safety measures", "स्वास्थ्य और सुरक्षा उपायों पर", "ಆರೋಗ್ಯ ಮತ್ತು ಸುರಕ್ಷತಾ ಕ್ರಮಗಳ ಕುರಿತು",
           "சுகாதாரம், பாதுகாப்பு நடவடிக்கைகள் குறித்து"),
    "SKILL": ("On skill upgradation", "कौशल उन्नयन पर", "ಕೌಶಲ್ಯ ಉನ್ನತೀಕರಣ ಕುರಿತು", "திறன் மேம்பாடு குறித்து"),
    "REVIEWED": ("Had a performance and career development review", "प्रदर्शन और करियर विकास समीक्षा हुई",
                 "ಕಾರ್ಯಕ್ಷಮತೆ ಮತ್ತು ವೃತ್ತಿ ಅಭಿವೃದ್ಧಿ ಪರಿಶೀಲನೆ ಆದವರು", "செயல்திறன், தொழில் வளர்ச்சி மதிப்பாய்வு செய்யப்பட்டோர்"),
    # safety
    "LTIFR": ("Lost time injury frequency rate (per million person-hours worked)", "लॉस्ट टाइम चोट आवृत्ति दर (प्रति दस लाख कार्य-घंटे)",
              "ಕೆಲಸ ನಷ್ಟದ ಗಾಯ ಆವರ್ತನ ದರ (ಪ್ರತಿ ಹತ್ತು ಲಕ್ಷ ಕೆಲಸದ ಗಂಟೆಗಳಿಗೆ)", "பணி இழப்புக் காய அதிர்வெண் (ஒரு மில்லியன் பணி நேரத்திற்கு)"),
    "REC": ("Total recordable work-related injuries", "कुल दर्ज करने योग्य कार्य-संबंधी चोटें", "ಒಟ್ಟು ದಾಖಲಿಸಬೇಕಾದ ಕೆಲಸ ಸಂಬಂಧಿತ ಗಾಯಗಳು",
            "பதிவு செய்ய வேண்டிய மொத்தப் பணி தொடர்பான காயங்கள்"),
    "FAT": ("Number of fatalities", "मृत्यु की संख्या", "ಸಾವುಗಳ ಸಂಖ್ಯೆ", "உயிரிழப்புகளின் எண்ணிக்கை"),
    "HCI": ("High consequence work-related injury or ill-health (excluding fatalities)", "गंभीर कार्य-संबंधी चोट या बीमारी (मृत्यु को छोड़कर)",
            "ಗಂಭೀರ ಕೆಲಸ ಸಂಬಂಧಿತ ಗಾಯ ಅಥವಾ ಅನಾರೋಗ್ಯ (ಸಾವುಗಳನ್ನು ಹೊರತುಪಡಿಸಿ)", "கடுமையான பணி தொடர்பான காயம் அல்லது உடல்நலக்குறைவு (உயிரிழப்புகள் தவிர)"),
    # complaints
    "WC": ("Working conditions", "कार्य परिस्थितियाँ", "ಕೆಲಸದ ಪರಿಸ್ಥಿತಿಗಳು", "பணிச் சூழல்"),
    "HSC": ("Health & safety", "स्वास्थ्य और सुरक्षा", "ಆರೋಗ್ಯ ಮತ್ತು ಸುರಕ್ಷತೆ", "சுகாதாரம், பாதுகாப்பு"),
    "SH": ("Sexual harassment", "यौन उत्पीड़न", "ಲೈಂಗಿಕ ಕಿರುಕುಳ", "பாலியல் துன்புறுத்தல்"),
    "DISC": ("Discrimination at workplace", "कार्यस्थल पर भेदभाव", "ಕೆಲಸದ ಸ್ಥಳದಲ್ಲಿ ತಾರತಮ್ಯ", "பணியிடப் பாகுபாடு"),
    "CHILD": ("Child labour", "बाल श्रम", "ಬಾಲ ಕಾರ್ಮಿಕ ಪದ್ಧತಿ", "குழந்தைத் தொழிலாளர் முறை"),
    "FORCED": ("Forced labour / involuntary labour", "बलात् / अनैच्छिक श्रम", "ಬಲವಂತದ / ಅನೈಚ್ಛಿಕ ದುಡಿಮೆ", "கட்டாய / விருப்பமில்லா உழைப்பு"),
    "WAGES": ("Wages", "वेतन", "ವೇತನ", "ஊதியம்"),
    "OTHER_HR": ("Other human rights related issues", "अन्य मानवाधिकार संबंधी मुद्दे", "ಇತರ ಮಾನವ ಹಕ್ಕುಗಳ ವಿಷಯಗಳು",
                 "பிற மனித உரிமை தொடர்பான பிரச்சினைகள்"),
    "FILED": ("Filed during the year", "वर्ष के दौरान दर्ज", "ವರ್ಷದಲ್ಲಿ ದಾಖಲಾದವು", "ஆண்டில் பதிவானவை"),
    "RECEIVED": ("Received during the year", "वर्ष के दौरान प्राप्त", "ವರ್ಷದಲ್ಲಿ ಸ್ವೀಕರಿಸಿದವು", "ஆண்டில் பெறப்பட்டவை"),
    "PENDING": ("Pending resolution at the end of the year", "वर्ष के अंत में समाधान लंबित", "ವರ್ಷಾಂತ್ಯದಲ್ಲಿ ಪರಿಹಾರ ಬಾಕಿ",
                "ஆண்டு இறுதியில் தீர்வு நிலுவையில் உள்ளவை"),
    "RESOLVED": ("Resolved during the year", "वर्ष के दौरान निपटाए गए", "ವರ್ಷದಲ್ಲಿ ಪರಿಹರಿಸಿದವು", "ஆண்டில் தீர்க்கப்பட்டவை"),
    "UPHELD": ("Complaints upheld", "सही पाई गई शिकायतें", "ಎತ್ತಿಹಿಡಿದ ದೂರುಗಳು", "உறுதிசெய்யப்பட்ட புகார்கள்"),
    # wages
    "EQ_MIN": ("Equal to minimum wage", "न्यूनतम वेतन के बराबर", "ಕನಿಷ್ಠ ವೇತನಕ್ಕೆ ಸಮಾನ", "குறைந்தபட்ச ஊதியத்திற்குச் சமம்"),
    "MORE_MIN": ("More than minimum wage", "न्यूनतम वेतन से अधिक", "ಕನಿಷ್ಠ ವೇತನಕ್ಕಿಂತ ಹೆಚ್ಚು", "குறைந்தபட்ச ஊதியத்தை விட அதிகம்"),
    "MEDIAN": ("Median remuneration (₹)", "माध्यिका पारिश्रमिक (₹)", "ಮಧ್ಯಮ ಸಂಭಾವನೆ (₹)", "இடைநிலை ஊதியம் (₹)"),
    "WAGES_F": ("Gross wages paid to females (₹)", "महिलाओं को दिया गया सकल वेतन (₹)", "ಮಹಿಳೆಯರಿಗೆ ಪಾವತಿಸಿದ ಒಟ್ಟು ವೇತನ (₹)",
                "பெண்களுக்கு வழங்கிய மொத்த ஊதியம் (₹)"),
    "WAGES_T": ("Total wages (₹)", "कुल वेतन (₹)", "ಒಟ್ಟು ವೇತನ (₹)", "மொத்த ஊதியம் (₹)"),
    "WAGES_F_PCT": ("Gross wages paid to females as % of total wages", "कुल वेतन में महिलाओं के सकल वेतन का %",
                    "ಒಟ್ಟು ವೇತನದಲ್ಲಿ ಮಹಿಳೆಯರ ವೇತನದ %", "மொத்த ஊதியத்தில் பெண்களுக்கான ஊதியம் %"),
    # P1
    "PROGRAMMES": ("Training and awareness programmes held", "आयोजित प्रशिक्षण और जागरूकता कार्यक्रम", "ನಡೆಸಿದ ತರಬೇತಿ ಮತ್ತು ಜಾಗೃತಿ ಕಾರ್ಯಕ್ರಮಗಳು",
                   "நடத்தப்பட்ட பயிற்சி, விழிப்புணர்வு நிகழ்ச்சிகள்"),
    "COVERED": ("% covered by the programmes", "कार्यक्रमों में शामिल %", "ಕಾರ್ಯಕ್ರಮಗಳಲ್ಲಿ ಒಳಗೊಂಡ %", "நிகழ்ச்சிகளில் பங்கேற்றோர் %"),
    "ANTI_CORR": ("% trained on anti-corruption", "भ्रष्टाचार-रोधी प्रशिक्षण प्राप्त %", "ಭ್ರಷ್ಟಾಚಾರ ವಿರೋಧಿ ತರಬೇತಿ ಪಡೆದ %",
                  "ஊழல் எதிர்ப்புப் பயிற்சி பெற்றோர் %"),
    "DISCIPLINARY": ("Disciplinary actions for bribery or corruption", "रिश्वत या भ्रष्टाचार के लिए अनुशासनात्मक कार्रवाई",
                     "ಲಂಚ ಅಥವಾ ಭ್ರಷ್ಟಾಚಾರಕ್ಕೆ ಶಿಸ್ತು ಕ್ರಮ", "லஞ்சம் அல்லது ஊழலுக்கான ஒழுங்கு நடவடிக்கைகள்"),
    "COI": ("Complaints on conflict of interest", "हितों के टकराव पर शिकायतें", "ಹಿತಾಸಕ್ತಿ ಸಂಘರ್ಷದ ದೂರುಗಳು", "நலன் முரண்பாடு குறித்த புகார்கள்"),
    "AC_POLICY": ("Anti-corruption or anti-bribery policy in place", "भ्रष्टाचार-रोधी या रिश्वत-रोधी नीति लागू",
                  "ಭ್ರಷ್ಟಾಚಾರ ಅಥವಾ ಲಂಚ ವಿರೋಧಿ ನೀತಿ ಜಾರಿಯಲ್ಲಿದೆ", "ஊழல் அல்லது லஞ்ச எதிர்ப்புக் கொள்கை நடைமுறையில் உள்ளது"),
    # P3 yes / no
    "ACCESSIBLE": ("Premises and offices accessible to differently abled employees and workers",
                   "परिसर और कार्यालय दिव्यांग कर्मचारियों और श्रमिकों के लिए सुलभ",
                   "ಆವರಣ ಮತ್ತು ಕಚೇರಿಗಳು ವಿಶೇಷ ಚೇತನ ನೌಕರರು ಮತ್ತು ಕಾರ್ಮಿಕರಿಗೆ ಸುಗಮ",
                   "வளாகங்களும் அலுவலகங்களும் மாற்றுத்திறனாளி ஊழியர்கள், தொழிலாளர்களுக்கு அணுகக்கூடியவை"),
    "EO_POLICY": ("Equal opportunity policy under the Rights of Persons with Disabilities Act, 2016",
                  "दिव्यांगजन अधिकार अधिनियम, 2016 के तहत समान अवसर नीति", "ವಿಕಲಚೇತನರ ಹಕ್ಕುಗಳ ಕಾಯ್ದೆ 2016ರ ಅಡಿ ಸಮಾನ ಅವಕಾಶ ನೀತಿ",
                  "மாற்றுத்திறனாளிகள் உரிமைச் சட்டம் 2016-இன் கீழ் சம வாய்ப்புக் கொள்கை"),
    "GRIEVANCE": ("Mechanism to receive and redress grievances", "शिकायत प्राप्त करने और निवारण की व्यवस्था", "ಕುಂದುಕೊರತೆ ಸ್ವೀಕರಿಸಿ ಪರಿಹರಿಸುವ ವ್ಯವಸ್ಥೆ",
                  "குறைகளைப் பெற்றுத் தீர்க்கும் முறை"),
    "HSMS": ("Occupational health and safety management system implemented", "व्यावसायिक स्वास्थ्य और सुरक्षा प्रबंधन प्रणाली लागू",
             "ಔದ್ಯೋಗಿಕ ಆರೋಗ್ಯ ಮತ್ತು ಸುರಕ್ಷತಾ ನಿರ್ವಹಣಾ ವ್ಯವಸ್ಥೆ ಜಾರಿಯಲ್ಲಿದೆ", "தொழில்சார் சுகாதார, பாதுகாப்பு மேலாண்மை அமைப்பு செயல்படுத்தப்பட்டுள்ளது"),
    # P7, P8, P9
    "ASSOC": ("Affiliations with trade and industry chambers or associations", "व्यापार और उद्योग मंडलों या संघों से संबद्धता",
              "ವ್ಯಾಪಾರ ಮತ್ತು ಕೈಗಾರಿಕಾ ಮಂಡಳಿ ಅಥವಾ ಸಂಘಗಳ ಸದಸ್ಯತ್ವ", "வர்த்தக, தொழில் சங்கங்களுடனான இணைப்புகள்"),
    "POLCON": ("Political contributions (₹)", "राजनीतिक योगदान (₹)", "ರಾಜಕೀಯ ದೇಣಿಗೆ (₹)", "அரசியல் நன்கொடைகள் (₹)"),
    "CSR_SPEND": ("Amount spent on CSR projects (₹)", "CSR परियोजनाओं पर व्यय (₹)", "CSR ಯೋಜನೆಗಳಿಗೆ ಮಾಡಿದ ವೆಚ್ಚ (₹)",
                  "CSR திட்டங்களுக்குச் செலவிட்ட தொகை (₹)"),
    "CSR_ASP": ("Spent in designated aspirational districts (₹)", "चिन्हित आकांक्षी जिलों में व्यय (₹)", "ಗುರುತಿಸಿದ ಮಹತ್ವಾಕಾಂಕ್ಷಿ ಜಿಲ್ಲೆಗಳಲ್ಲಿ ವೆಚ್ಚ (₹)",
                "முன்னேற விழையும் மாவட்டங்களில் செலவு (₹)"),
    "BENEFITTED": ("Persons benefitted", "लाभान्वित व्यक्ति", "ಪ್ರಯೋಜನ ಪಡೆದ ವ್ಯಕ್ತಿಗಳು", "பயனடைந்தோர்"),
    "VULNERABLE": ("Beneficiaries from vulnerable and marginalised groups", "कमज़ोर और वंचित समूहों के लाभार्थी",
                   "ದುರ್ಬಲ ಮತ್ತು ಅಂಚಿನಲ್ಲಿರುವ ಗುಂಪುಗಳ ಫಲಾನುಭವಿಗಳು", "பாதிக்கப்படக்கூடிய, விளிம்புநிலைக் குழுக்களின் பயனாளிகள்"),
    "VULNERABLE_PCT": ("% of beneficiaries from vulnerable and marginalised groups", "कमज़ोर और वंचित समूहों के लाभार्थियों का %",
                       "ದುರ್ಬಲ ಮತ್ತು ಅಂಚಿನಲ್ಲಿರುವ ಗುಂಪುಗಳ ಫಲಾನುಭವಿಗಳ %", "பாதிக்கப்படக்கூடிய குழுக்களின் பயனாளிகள் %"),
    "DP": ("Data privacy", "डेटा गोपनीयता", "ದತ್ತಾಂಶ ಗೌಪ್ಯತೆ", "தரவுத் தனியுரிமை"),
    "ADV": ("Advertising", "विज्ञापन", "ಜಾಹೀರಾತು", "விளம்பரம்"),
    "CYBER": ("Cyber-security", "साइबर सुरक्षा", "ಸೈಬರ್ ಭದ್ರತೆ", "இணையப் பாதுகாப்பு"),
    "ESSENTIAL": ("Delivery of essential services", "आवश्यक सेवाओं की आपूर्ति", "ಅಗತ್ಯ ಸೇವೆಗಳ ವಿತರಣೆ", "அத்தியாவசிய சேவைகள் வழங்கல்"),
    "RTP": ("Restrictive trade practices", "प्रतिबंधात्मक व्यापार प्रथाएँ", "ನಿರ್ಬಂಧಿತ ವ್ಯಾಪಾರ ಪದ್ಧತಿಗಳು", "கட்டுப்படுத்தும் வர்த்தக நடைமுறைகள்"),
    "UTP": ("Unfair trade practices", "अनुचित व्यापार प्रथाएँ", "ಅನ್ಯಾಯದ ವ್ಯಾಪಾರ ಪದ್ಧತಿಗಳು", "நியாயமற்ற வர்த்தக நடைமுறைகள்"),
    "OTHER": ("Other", "अन्य", "ಇತರೆ", "பிற"),
    "CYBER_POLICY": ("Framework or policy on cyber security and data privacy risks", "साइबर सुरक्षा और डेटा गोपनीयता जोखिमों पर नीति",
                     "ಸೈಬರ್ ಭದ್ರತೆ ಮತ್ತು ದತ್ತಾಂಶ ಗೌಪ್ಯತೆ ಅಪಾಯಗಳ ನೀತಿ", "இணையப் பாதுகாப்பு, தரவுத் தனியுரிமை அபாயங்கள் குறித்த கொள்கை"),
    "BREACHES": ("Instances of data breaches", "डेटा उल्लंघन की घटनाएँ", "ದತ್ತಾಂಶ ಉಲ್ಲಂಘನೆ ಪ್ರಕರಣಗಳು", "தரவு மீறல் நிகழ்வுகள்"),
    "BREACH_PII": ("% of data breaches involving customers' personally identifiable information",
                   "ग्राहकों की व्यक्तिगत पहचान योग्य जानकारी वाले उल्लंघनों का %", "ಗ್ರಾಹಕರ ವೈಯಕ್ತಿಕ ಗುರುತಿನ ಮಾಹಿತಿ ಒಳಗೊಂಡ ಉಲ್ಲಂಘನೆಗಳ %",
                   "வாடிக்கையாளர் தனிப்பட்ட அடையாளத் தகவல் தொடர்பான மீறல்கள் %"),
}


def lab(*parts: Tx | str) -> Tx:
    """Join labels with an en dash, language by language. A plain string is a key of ``V``."""
    ts = [V[p] if isinstance(p, str) else p for p in parts]
    return tuple(" – ".join(t[i] for t in ts) for i in range(4))  # type: ignore[return-value]


def pick(t: Tx, lang: str) -> str:
    return t[LANGS.index(lang)] if lang in LANGS and t[LANGS.index(lang)] else t[0]


# ── cells, columns, tables ──────────────────────────────────────────────────
@dataclass(frozen=True)
class Cell:
    code: str
    op: str = "IN"  # IN entered | SUM | PCT | LTIFR worked out | REF a figure entered elsewhere
    args: tuple[str, ...] = ()
    unit: str = "count"  # count | INR | % | flag | h | per mn h
    agg: str = "SUM"  # IN only: how one year's entries combine — summed, or the latest (a rate, a median, a yes / no)


@dataclass(frozen=True)
class Col:
    key: str
    label: Tx
    form: bool = True  # shown on the form (entered, or read-only when worked out)
    report: bool = True  # shown in the BRSR table


@dataclass
class Table:
    key: str
    brsr: str  # BRSR question ID, e.g. "C.P3.E1a"
    principle: str  # "A" (Section A) or "P1" … "P9"
    title: Tx
    owner: str  # HR | SAFETY | LEGAL | CSR | CUSTOMER | FINANCE
    gri: tuple[str, ...]
    rows: list[tuple[str, Tx]]
    cols: list[Col]
    cells: dict[tuple[str, str], Cell]
    indicator: str = "ESSENTIAL"
    layout: bool = True  # the BRSR report shows it as a table
    feed: str | None = None  # filled by a monthly feed (SafeOps360), not on the form
    hidden: list[Cell] = field(default_factory=list)  # worked-out steps no column shows
    xbrl: str | None = None
    note: Tx | None = None

    def cell(self, row: str, col: str) -> Cell | None:
        return self.cells.get((row, col))


def _c(key: str, row: str, col: str, **kw) -> Cell:
    return Cell(f"S_{key}_{row}_{col}", **kw)


GENDERS = ("M", "F")
_HC = {"EP": "HC_EMP_PERM_{g}", "EO": "HC_EMP_OTHER_{g}", "WP": "HC_WRK_PERM_{g}", "WO": "HC_WRK_CONTRACT_{g}"}


def hc(group: str, g: str) -> str:
    """The headcount a coverage share is taken of: one category, or employees / workers as a whole."""
    if group in _HC:
        return _HC[group].format(g=g) if g in GENDERS else f"S_A18A_{group}_A"
    tot = {"EMP": "TE", "WRK": "TW"}[group]
    return f"S_A18A_{tot}_{'A' if g == 'T' else g}"


def _headcount(key: str, brsr: str, title: Tx, codes, gri: tuple[str, ...], xbrl: str | None, note: Tx | None = None) -> Table:
    """Section A, question 18: a category per row, male and female numbers, the total and each share."""
    rows = [("EP", V["EP"]), ("EO", V["EO"]), ("TE", lab("TE", ("(D + E)",) * 4)), ("WP", V["WP"]), ("WO", V["WO"]),
            ("TW", lab("TW", ("(F + G)",) * 4))]
    cols = [Col("A", V["TOTAL_A"], form=False), Col("M", V["MALE_B"]), Col("MP", V["PCT_BA"], form=False), Col("F", V["FEMALE_C"]),
            Col("FP", V["PCT_CA"], form=False)]
    cells: dict[tuple[str, str], Cell] = {}
    for grp in ("EP", "EO", "WP", "WO"):
        for g in GENDERS:
            cells[(grp, g)] = Cell(codes(grp, g))
    for tot, parts in (("TE", ("EP", "EO")), ("TW", ("WP", "WO"))):
        for g in GENDERS:
            cells[(tot, g)] = _c(key, tot, g, op="SUM", args=tuple(cells[(p, g)].code for p in parts))
    for grp, _ in rows:
        a = _c(key, grp, "A", op="SUM", args=(cells[(grp, "M")].code, cells[(grp, "F")].code))
        cells[(grp, "A")] = a
        cells[(grp, "MP")] = _c(key, grp, "MP", op="PCT", args=(cells[(grp, "M")].code, a.code), unit="%")
        cells[(grp, "FP")] = _c(key, grp, "FP", op="PCT", args=(cells[(grp, "F")].code, a.code), unit="%")
    return Table(key, brsr, "A", title, "HR", gri, rows, cols, cells, xbrl=xbrl, note=note)


def _coverage(key: str, brsr: str, principle: str, title: Tx, groups: tuple[str, ...], measures: tuple[str, ...], owner: str,
              gri: tuple[str, ...], xbrl: str | None = None, indicator: str = "ESSENTIAL") -> Table:
    """A category and gender per row; the total of the row (A) from the headcount, then the number with
    each benefit or training and its share of A."""
    rows, cells = [], {}
    cols = [Col("A", V["TOTAL_A"])]
    for m in measures:
        cols += [Col(m, lab(m, "NO")), Col(f"{m}_P", lab(m, "PCT"), form=False)]
    for grp in groups:
        for g in (*GENDERS, "T"):
            r = f"{grp}_{g}"
            rows.append((r, lab(grp, g)))
            cells[(r, "A")] = Cell(hc(grp, g), op="REF")
            for m in measures:
                if g == "T":
                    n = _c(key, r, m, op="SUM", args=(cells[(f"{grp}_M", m)].code, cells[(f"{grp}_F", m)].code))
                else:
                    n = _c(key, r, m)
                cells[(r, m)] = n
                cells[(r, f"{m}_P")] = _c(key, r, f"{m}_P", op="PCT", args=(n.code, hc(grp, g)), unit="%")
    return Table(key, brsr, principle, title, owner, gri, rows, cols, cells, xbrl=xbrl, indicator=indicator)


def _counts(key: str, brsr: str, principle: str, title: Tx, rows: tuple[str, ...], cols: tuple[str, ...], owner: str, gri: tuple[str, ...],
            reuse: dict[tuple[str, str], str] | None = None, unit: str = "count", xbrl: str | None = None, indicator: str = "ESSENTIAL",
            units: dict[str, str] | None = None) -> Table:
    """Every cell entered: complaints filed / pending / resolved, a number per category, an amount per line."""
    reuse, units = reuse or {}, units or {}
    cells = {}
    for r in rows:
        for c in cols:
            u = units.get(c) or units.get(r) or unit
            agg = "LAST" if u in ("%", "flag") else "SUM"
            cells[(r, c)] = Cell(reuse[(r, c)], unit=u, agg=agg) if (r, c) in reuse else _c(key, r, c, unit=u, agg=agg)
    return Table(key, brsr, principle, title, owner, gri, [(r, V[r]) for r in rows], [Col(c, V[c]) for c in cols], cells,
                 xbrl=xbrl, indicator=indicator)


def _yes_no(key: str, brsr: str, principle: str, title: Tx, rows: tuple[str, ...], owner: str, gri: tuple[str, ...]) -> Table:
    return _counts(key, brsr, principle, title, rows, ("YN",), owner, gri, unit="flag")


def _turnover() -> Table:
    key, rows, cells = "A20", [("EP", V["EP"]), ("WP", V["WP"])], {}
    cols = [Col("LM", lab("LEAVERS", "M"), report=False), Col("LF", lab("LEAVERS", "F"), report=False),
            Col("M", lab("TURNOVER", "M"), form=False), Col("F", lab("TURNOVER", "F"), form=False), Col("T", lab("TURNOVER", "T"), form=False)]
    hidden = []
    for grp, _ in rows:
        lm, lf = _c(key, grp, "LM"), _c(key, grp, "LF")
        lt = _c(key, grp, "LT", op="SUM", args=(lm.code, lf.code))
        hidden.append(lt)
        cells[(grp, "LM")], cells[(grp, "LF")] = lm, lf
        cells[(grp, "M")] = _c(key, grp, "M", op="PCT", args=(lm.code, hc(grp, "M")), unit="%")
        cells[(grp, "F")] = _c(key, grp, "F", op="PCT", args=(lf.code, hc(grp, "F")), unit="%")
        cells[(grp, "T")] = _c(key, grp, "T", op="PCT", args=(lt.code, hc(grp, "T")), unit="%")
    return Table(key, "A.IV.20", "A", ("Turnover rate for permanent employees and workers", "स्थायी कर्मचारियों और श्रमिकों की टर्नओवर दर",
                                       "ಕಾಯಂ ನೌಕರರು ಮತ್ತು ಕಾರ್ಮಿಕರ ತೊರೆಯುವಿಕೆ ದರ", "நிரந்தர ஊழியர்கள், தொழிலாளர்களின் விலகல் விகிதம்"),
                 "HR", ("401-1",), rows, cols, cells, hidden=hidden, xbrl="TurnoverRateForPermanentEmployees",
                 note=("Leavers ÷ year-end headcount of the category × 100.", "छोड़ने वाले ÷ वर्ष के अंत की संख्या × 100।",
                       "ತೊರೆದವರು ÷ ವರ್ಷಾಂತ್ಯದ ಸಂಖ್ಯೆ × 100.", "விலகியவர்கள் ÷ ஆண்டு இறுதி எண்ணிக்கை × 100."))


def _parental_leave() -> Table:
    key, cells, hidden = "P3E5", {}, []
    groups = ("EP", "WP")
    cols = []
    for grp in groups:
        cols += [Col(f"{grp}_TOOK", lab(grp, "TOOK"), report=False), Col(f"{grp}_RET", lab(grp, "RETURNED"), report=False),
                 Col(f"{grp}_KEPT", lab(grp, "KEPT"), report=False)]
    for grp in groups:
        cols += [Col(f"{grp}_RTW", lab(grp, "RTW"), form=False), Col(f"{grp}_RR", lab(grp, "RR"), form=False)]
    rows = [("M", V["M"]), ("F", V["F"]), ("T", V["T"])]
    for grp in groups:
        for part in ("TOOK", "RET", "KEPT"):
            for g in GENDERS:
                cells[(g, f"{grp}_{part}")] = _c(key, g, f"{grp}_{part}")
            cells[("T", f"{grp}_{part}")] = _c(key, "T", f"{grp}_{part}", op="SUM",
                                                args=tuple(cells[(g, f"{grp}_{part}")].code for g in GENDERS))
        for g, _ in rows:
            took, ret, kept = (cells[(g, f"{grp}_{p}")].code for p in ("TOOK", "RET", "KEPT"))
            cells[(g, f"{grp}_RTW")] = _c(key, g, f"{grp}_RTW", op="PCT", args=(ret, took), unit="%")
            cells[(g, f"{grp}_RR")] = _c(key, g, f"{grp}_RR", op="PCT", args=(kept, ret), unit="%")
    return Table(key, "C.P3.E5", "P3", ("Return to work and retention after parental leave", "पैतृक अवकाश के बाद काम पर वापसी और प्रतिधारण",
                                         "ಪೋಷಕರ ರಜೆಯ ನಂತರ ಕೆಲಸಕ್ಕೆ ಮರಳುವಿಕೆ ಮತ್ತು ಉಳಿಕೆ", "பெற்றோர் விடுப்புக்குப் பின் பணிக்குத் திரும்புதல், தக்கவைப்பு"),
                 "HR", ("401-3",), rows, cols, cells, hidden=hidden, xbrl="ReturnToWorkAndRetentionRatesOfPermanentEmployeesAndWorkers")


# Filled every month by the SafeOps360 feed, per site. (code, en, hi, kn, ta, unit)
FEED_METRICS: list[tuple[str, str, str, str, str, str]] = [
    ("MANHOURS_EMP_PERM_H", "Hours worked — permanent employees", "कार्य-घंटे — स्थायी कर्मचारी", "ಕೆಲಸದ ಗಂಟೆಗಳು — ಕಾಯಂ ನೌಕರರು",
     "பணி நேரம் — நிரந்தர ஊழியர்கள்", "h"),
    ("MANHOURS_EMP_OTHER_H", "Hours worked — other than permanent employees", "कार्य-घंटे — अन्य कर्मचारी", "ಕೆಲಸದ ಗಂಟೆಗಳು — ಕಾಯಂ ಅಲ್ಲದ ನೌಕರರು",
     "பணி நேரம் — நிரந்தரமல்லாத ஊழியர்கள்", "h"),
    ("MANHOURS_WRK_PERM_H", "Hours worked — permanent workers", "कार्य-घंटे — स्थायी श्रमिक", "ಕೆಲಸದ ಗಂಟೆಗಳು — ಕಾಯಂ ಕಾರ್ಮಿಕರು",
     "பணி நேரம் — நிரந்தரத் தொழிலாளர்கள்", "h"),
    ("MANHOURS_WRK_OTHER_H", "Hours worked — other than permanent workers", "कार्य-घंटे — अन्य श्रमिक", "ಕೆಲಸದ ಗಂಟೆಗಳು — ಕಾಯಂ ಅಲ್ಲದ ಕಾರ್ಮಿಕರು",
     "பணி நேரம் — நிரந்தரமல்லாத தொழிலாளர்கள்", "h"),
    ("LTI_EMP_COUNT", "Lost-time injuries — employees", "लॉस्ट-टाइम चोटें — कर्मचारी", "ಕೆಲಸ ನಷ್ಟದ ಗಾಯಗಳು — ನೌಕರರು", "பணி இழப்புக் காயங்கள் — ஊழியர்கள்", "count"),
    ("LTI_WRK_COUNT", "Lost-time injuries — workers", "लॉस्ट-टाइम चोटें — श्रमिक", "ಕೆಲಸ ನಷ್ಟದ ಗಾಯಗಳು — ಕಾರ್ಮಿಕರು", "பணி இழப்புக் காயங்கள் — தொழிலாளர்கள்", "count"),
    ("FATALITY_EMP_COUNT", "Fatalities — employees", "मृत्यु — कर्मचारी", "ಸಾವು — ನೌಕರರು", "உயிரிழப்புகள் — ஊழியர்கள்", "count"),
    ("FATALITY_WRK_COUNT", "Fatalities — workers", "मृत्यु — श्रमिक", "ಸಾವು — ಕಾರ್ಮಿಕರು", "உயிரிழப்புகள் — தொழிலாளர்கள்", "count"),
    ("HCI_EMP_COUNT", "High-consequence injuries — employees", "गंभीर चोटें — कर्मचारी", "ಗಂಭೀರ ಗಾಯಗಳು — ನೌಕರರು", "கடுமையான காயங்கள் — ஊழியர்கள்", "count"),
    ("HCI_WRK_COUNT", "High-consequence injuries — workers", "गंभीर चोटें — श्रमिक", "ಗಂಭೀರ ಗಾಯಗಳು — ಕಾರ್ಮಿಕರು", "கடுமையான காயங்கள் — தொழிலாளர்கள்", "count"),
    ("RECORDABLE_EMP_COUNT", "Recordable injuries — employees", "दर्ज योग्य चोटें — कर्मचारी", "ದಾಖಲಿಸಬೇಕಾದ ಗಾಯಗಳು — ನೌಕರರು",
     "பதிவு செய்ய வேண்டிய காயங்கள் — ஊழியர்கள்", "count"),
    ("RECORDABLE_WRK_COUNT", "Recordable injuries — workers", "दर्ज योग्य चोटें — श्रमिक", "ದಾಖಲಿಸಬೇಕಾದ ಗಾಯಗಳು — ಕಾರ್ಮಿಕರು",
     "பதிவு செய்ய வேண்டிய காயங்கள் — தொழிலாளர்கள்", "count"),
    ("SAFETY_INCIDENT_COUNT", "Safety-related incidents", "सुरक्षा संबंधी घटनाएँ", "ಸುರಕ್ಷತೆ ಸಂಬಂಧಿತ ಘಟನೆಗಳು", "பாதுகாப்பு தொடர்பான சம்பவங்கள்", "count"),
    ("HS_TRAINED_COUNT", "People trained on health and safety", "स्वास्थ्य और सुरक्षा पर प्रशिक्षित लोग", "ಆರೋಗ್ಯ ಮತ್ತು ಸುರಕ್ಷತೆ ತರಬೇತಿ ಪಡೆದವರು",
     "சுகாதாரம், பாதுகாப்பு பயிற்சி பெற்றோர்", "count"),
]
# What the feed sends each site-month: its own metrics and the four the safety return used to fill.
FEED_CODES = [m[0] for m in FEED_METRICS] + ["MANHOURS_H", "LTI_COUNT", "RECORDABLE_COUNT", "FATALITY_COUNT", "NEAR_MISS_COUNT"]


def _safety() -> Table:
    key, cells, hidden = "P3E11", {}, []
    for grp, parts in (("EMP", ("MANHOURS_EMP_PERM_H", "MANHOURS_EMP_OTHER_H")), ("WRK", ("MANHOURS_WRK_PERM_H", "MANHOURS_WRK_OTHER_H"))):
        mh = _c(key, "MH", grp, op="SUM", args=parts, unit="h")
        hidden.append(mh)
        cells[("LTIFR", grp)] = _c(key, "LTIFR", grp, op="LTIFR", args=(f"LTI_{grp}_COUNT", f"FATALITY_{grp}_COUNT", mh.code), unit="per mn h")
        cells[("REC", grp)] = Cell(f"RECORDABLE_{grp}_COUNT", op="REF")
        cells[("FAT", grp)] = Cell(f"FATALITY_{grp}_COUNT", op="REF")
        cells[("HCI", grp)] = Cell(f"HCI_{grp}_COUNT", op="REF")
    rows = [(r, V[r]) for r in ("LTIFR", "REC", "FAT", "HCI")]
    return Table(key, "C.P3.E11", "P3", ("Safety-related incidents", "सुरक्षा संबंधी घटनाएँ", "ಸುರಕ್ಷತೆ ಸಂಬಂಧಿತ ಘಟನೆಗಳು", "பாதுகாப்பு தொடர்பான சம்பவங்கள்"),
                 "SAFETY", ("403-9",), rows, [Col("EMP", V["EMP"]), Col("WRK", V["WRK"])], cells, feed="safeops360", hidden=hidden,
                 xbrl="SafetyRelatedIncidents",
                 note=("Filled every month from SafeOps360, site by site. LTIFR = (lost-time injuries + fatalities) × 1,000,000 ÷ hours worked.",
                       "हर महीने SafeOps360 से, साइट के अनुसार। LTIFR = (लॉस्ट-टाइम चोटें + मृत्यु) × 10,00,000 ÷ कार्य-घंटे।",
                       "ಪ್ರತಿ ತಿಂಗಳು SafeOps360ನಿಂದ, ತಾಣವಾರು. LTIFR = (ಕೆಲಸ ನಷ್ಟದ ಗಾಯಗಳು + ಸಾವು) × 10,00,000 ÷ ಕೆಲಸದ ಗಂಟೆಗಳು.",
                       "ஒவ்வொரு மாதமும் SafeOps360-இலிருந்து, தளம் வாரியாக. LTIFR = (பணி இழப்புக் காயங்கள் + உயிரிழப்புகள்) × 10,00,000 ÷ பணி நேரம்."))


def _median() -> Table:
    key, cells = "P5E3A", {}
    rows = ("BOD", "KMP", "EMP_OTHER", "WRK")
    cols = []
    for g in GENDERS:
        cols += [Col(f"{g}_N", lab(g, "NO")), Col(f"{g}_MED", lab(g, "MEDIAN"))]
    for r in rows:
        for g in GENDERS:
            cells[(r, f"{g}_N")] = _c(key, r, f"{g}_N")
            cells[(r, f"{g}_MED")] = _c(key, r, f"{g}_MED", unit="INR", agg="LAST")
    return Table(key, "C.P5.E3a", "P5", ("Median remuneration by gender", "लिंग के अनुसार माध्यिका पारिश्रमिक", "ಲಿಂಗವಾರು ಮಧ್ಯಮ ಸಂಭಾವನೆ",
                                          "பாலின வாரியான இடைநிலை ஊதியம்"),
                 "HR", ("405-2",), [(r, V[r]) for r in rows], cols, cells, xbrl="MedianRemunerationOrSalaryOrWages")


def _wages() -> Table:
    cells = {("WAGES_F", "VALUE"): Cell("WAGES_FEMALE_INR", unit="INR"), ("WAGES_T", "VALUE"): Cell("WAGES_TOTAL_INR", unit="INR"),
             ("WAGES_F_PCT", "VALUE"): Cell("WAGES_FEMALE_PCT", op="REF", unit="%")}
    return Table("P5E3B", "C.P5.E3b", "P5", ("Gross wages paid to females", "महिलाओं को दिया गया सकल वेतन", "ಮಹಿಳೆಯರಿಗೆ ಪಾವತಿಸಿದ ಒಟ್ಟು ವೇತನ",
                                              "பெண்களுக்கு வழங்கிய மொத்த ஊதியம்"),
                 "HR", ("405-2",), [(r, V[r]) for r in ("WAGES_F", "WAGES_T", "WAGES_F_PCT")], [Col("VALUE", V["VALUE"])], cells,
                 xbrl="GrossWagesPaidToFemalesAsPercentageOfTotalWages")


def _csr() -> Table:
    cells = {(r, "VALUE"): _c("P8L6", r, "VALUE", unit="INR" if r in ("CSR_SPEND", "CSR_ASP") else "count")
             for r in ("CSR_SPEND", "CSR_ASP", "BENEFITTED", "VULNERABLE")}
    cells[("VULNERABLE_PCT", "VALUE")] = _c("P8L6", "VULNERABLE_PCT", "VALUE", op="PCT",
                                            args=(cells[("VULNERABLE", "VALUE")].code, cells[("BENEFITTED", "VALUE")].code), unit="%")
    rows = ("CSR_SPEND", "CSR_ASP", "BENEFITTED", "VULNERABLE", "VULNERABLE_PCT")
    return Table("P8L6", "C.P8.L6", "P8", ("CSR spend and beneficiaries", "CSR व्यय और लाभार्थी", "CSR ವೆಚ್ಚ ಮತ್ತು ಫಲಾನುಭವಿಗಳು", "CSR செலவு, பயனாளிகள்"),
                 "CSR", ("413-1",), [(r, V[r]) for r in rows], [Col("VALUE", V["VALUE"])], cells, indicator="LEADERSHIP",
                 xbrl="DetailsOfBeneficiariesOfCSRProjects")


def _t(en: str, hi: str, kn: str, ta: str) -> Tx:
    return (en, hi, kn, ta)


TABLES: list[Table] = [
    # ── Section A ──
    _headcount("A18A", "A.IV.18", _t("Employees and workers (including differently abled)", "कर्मचारी और श्रमिक (दिव्यांग सहित)",
                                     "ನೌಕರರು ಮತ್ತು ಕಾರ್ಮಿಕರು (ವಿಶೇಷ ಚೇತನರು ಸೇರಿ)", "ஊழியர்கள், தொழிலாளர்கள் (மாற்றுத்திறனாளிகள் உட்பட)"),
               lambda grp, g: hc(grp, g), ("2-7", "2-8", "405-1"), "TotalEmployeesAndWorkers"),
    _headcount("A18B", "A.IV.18b", _t("Differently abled employees and workers", "दिव्यांग कर्मचारी और श्रमिक", "ವಿಶೇಷ ಚೇತನ ನೌಕರರು ಮತ್ತು ಕಾರ್ಮಿಕರು",
                                      "மாற்றுத்திறனாளி ஊழியர்கள், தொழிலாளர்கள்"),
               lambda grp, g: f"S_A18B_{grp}_{g}", ("405-1",), "DifferentlyAbledEmployeesAndWorkers"),
    _counts("A19", "A.IV.19", "A", _t("Participation of women on the Board and among KMP", "बोर्ड और KMP में महिलाओं की भागीदारी",
                                      "ಮಂಡಳಿ ಮತ್ತು KMPಯಲ್ಲಿ ಮಹಿಳೆಯರ ಪಾಲ್ಗೊಳ್ಳುವಿಕೆ", "இயக்குநர் குழு, KMP-இல் பெண்களின் பங்கேற்பு"),
            ("BOD", "KMP"), ("TOTAL_A", "FEMALES_B"), "LEGAL", ("405-1",), xbrl="PercentageOfWomenEmployeesAndWorkers"),
    _turnover(),
    # ── P1 ──
    _counts("P1E1", "C.P1.E1", "P1", _t("Training and awareness programmes (including anti-corruption)",
                                        "प्रशिक्षण और जागरूकता कार्यक्रम (भ्रष्टाचार-रोधी सहित)", "ತರಬೇತಿ ಮತ್ತು ಜಾಗೃತಿ ಕಾರ್ಯಕ್ರಮಗಳು (ಭ್ರಷ್ಟಾಚಾರ ವಿರೋಧಿ ಸೇರಿ)",
                                        "பயிற்சி, விழிப்புணர்வு நிகழ்ச்சிகள் (ஊழல் எதிர்ப்பு உட்பட)"),
            ("BOD", "KMP", "EMP_OTHER", "WRK"), ("PROGRAMMES", "COVERED", "ANTI_CORR"), "LEGAL", ("205-2",),
            units={"COVERED": "%", "ANTI_CORR": "%"}, xbrl="PercentageCoverageByTrainingAndAwarenessProgrammes"),
    _yes_no("P1E4", "C.P1.E4", "P1", _t("Anti-corruption or anti-bribery policy", "भ्रष्टाचार-रोधी या रिश्वत-रोधी नीति",
                                         "ಭ್ರಷ್ಟಾಚಾರ ಅಥವಾ ಲಂಚ ವಿರೋಧಿ ನೀತಿ", "ஊழல் அல்லது லஞ்ச எதிர்ப்புக் கொள்கை"), ("AC_POLICY",), "LEGAL", ("205-1",)),
    _counts("P1E5", "C.P1.E5", "P1", _t("Disciplinary action for bribery or corruption", "रिश्वत या भ्रष्टाचार के लिए अनुशासनात्मक कार्रवाई",
                                        "ಲಂಚ ಅಥವಾ ಭ್ರಷ್ಟಾಚಾರಕ್ಕೆ ಶಿಸ್ತು ಕ್ರಮ", "லஞ்சம் அல்லது ஊழலுக்கான ஒழுங்கு நடவடிக்கைகள்"),
            ("DIR", "KMP", "EMP", "WRK"), ("DISCIPLINARY",), "LEGAL", ("205-3",), xbrl="NumberOfDisciplinaryActionsForBriberyOrCorruption"),
    _counts("P1E6", "C.P1.E6", "P1", _t("Complaints on conflicts of interest", "हितों के टकराव पर शिकायतें", "ಹಿತಾಸಕ್ತಿ ಸಂಘರ್ಷದ ದೂರುಗಳು",
                                        "நலன் முரண்பாடு குறித்த புகார்கள்"),
            ("DIR", "KMP"), ("COI",), "LEGAL", ("2-15",), xbrl="NumberOfComplaintsInRelationToConflictOfInterest"),
    # ── P3 ──
    _coverage("P3E1A", "C.P3.E1a", "P3", _t("Well-being measures — employees", "कल्याण उपाय — कर्मचारी", "ಕ್ಷೇಮ ಕ್ರಮಗಳು — ನೌಕರರು",
                                            "நலன் நடவடிக்கைகள் — ஊழியர்கள்"),
              ("EP", "EO"), ("HEALTH", "ACCIDENT", "MATERNITY", "PATERNITY", "DAYCARE"), "HR", ("401-2",),
              xbrl="DetailsOfMeasuresForTheWellBeingOfEmployees"),
    _coverage("P3E1B", "C.P3.E1b", "P3", _t("Well-being measures — workers", "कल्याण उपाय — श्रमिक", "ಕ್ಷೇಮ ಕ್ರಮಗಳು — ಕಾರ್ಮಿಕರು",
                                            "நலன் நடவடிக்கைகள் — தொழிலாளர்கள்"),
              ("WP", "WO"), ("HEALTH", "ACCIDENT", "MATERNITY", "PATERNITY", "DAYCARE"), "HR", ("401-2",),
              xbrl="DetailsOfMeasuresForTheWellBeingOfWorkers"),
    _counts("P3E2", "C.P3.E2", "P3", _t("Retirement benefits", "सेवानिवृत्ति लाभ", "ನಿವೃತ್ತಿ ಸೌಲಭ್ಯಗಳು", "ஓய்வூதியப் பலன்கள்"),
            ("PF", "GRATUITY", "ESI", "OTHERS"), ("EMP_COVERED", "WRK_COVERED", "DEPOSITED"), "HR", ("201-3",),
            units={"EMP_COVERED": "%", "WRK_COVERED": "%", "DEPOSITED": "flag"}, xbrl="DetailsOfRetirementBenefits"),
    _yes_no("P3E3", "C.P3.E3", "P3", _t("Accessibility of workplaces", "कार्यस्थलों की सुगम्यता", "ಕೆಲಸದ ಸ್ಥಳಗಳ ಸುಗಮ್ಯತೆ", "பணியிட அணுகல்தன்மை"),
            ("ACCESSIBLE",), "SAFETY", ("405-1",)),
    _yes_no("P3E4", "C.P3.E4", "P3", _t("Equal opportunity policy", "समान अवसर नीति", "ಸಮಾನ ಅವಕಾಶ ನೀತಿ", "சம வாய்ப்புக் கொள்கை"),
            ("EO_POLICY",), "HR", ("405-1",)),
    _parental_leave(),
    _counts("P3E6", "C.P3.E6", "P3", _t("Grievance redressal mechanisms", "शिकायत निवारण व्यवस्था", "ಕುಂದುಕೊರತೆ ಪರಿಹಾರ ವ್ಯವಸ್ಥೆ", "குறை தீர்க்கும் முறைகள்"),
            ("WP", "WO", "EP", "EO"), ("GRIEVANCE",), "HR", ("2-25",), unit="flag"),
    _coverage("P3E8", "C.P3.E8", "P3", _t("Training of employees and workers", "कर्मचारियों और श्रमिकों का प्रशिक्षण", "ನೌಕರರು ಮತ್ತು ಕಾರ್ಮಿಕರ ತರಬೇತಿ",
                                          "ஊழியர்கள், தொழிலாளர்களுக்கான பயிற்சி"),
              ("EMP", "WRK"), ("HS", "SKILL"), "HR", ("403-5", "404-1", "404-2"), xbrl="DetailsOfTrainingGivenToEmployeesAndWorkers"),
    _coverage("P3E9", "C.P3.E9", "P3", _t("Performance and career development reviews", "प्रदर्शन और करियर विकास समीक्षा",
                                          "ಕಾರ್ಯಕ್ಷಮತೆ ಮತ್ತು ವೃತ್ತಿ ಅಭಿವೃದ್ಧಿ ಪರಿಶೀಲನೆ", "செயல்திறன், தொழில் வளர்ச்சி மதிப்பாய்வுகள்"),
              ("EMP", "WRK"), ("REVIEWED",), "HR", ("404-3",), xbrl="DetailsOfPerformanceAndCareerDevelopmentReviews"),
    _yes_no("P3E10", "C.P3.E10", "P3", _t("Health and safety management system", "स्वास्थ्य और सुरक्षा प्रबंधन प्रणाली",
                                          "ಆರೋಗ್ಯ ಮತ್ತು ಸುರಕ್ಷತಾ ನಿರ್ವಹಣಾ ವ್ಯವಸ್ಥೆ", "சுகாதார, பாதுகாப்பு மேலாண்மை அமைப்பு"), ("HSMS",), "SAFETY", ("403-1",)),
    _safety(),
    _counts("P3E13", "C.P3.E13", "P3", _t("Complaints on working conditions and health & safety", "कार्य परिस्थितियों और स्वास्थ्य-सुरक्षा पर शिकायतें",
                                          "ಕೆಲಸದ ಪರಿಸ್ಥಿತಿ ಮತ್ತು ಆರೋಗ್ಯ-ಸುರಕ್ಷತೆ ಕುರಿತ ದೂರುಗಳು", "பணிச் சூழல், சுகாதாரம்-பாதுகாப்பு குறித்த புகார்கள்"),
            ("WC", "HSC"), ("FILED", "PENDING", "RESOLVED"), "SAFETY", ("403-2",), xbrl="NumberOfComplaintsOnWorkingConditionsAndHealthAndSafety"),
    # ── P5 ──
    _coverage("P5E2", "C.P5.E2", "P5", _t("Minimum wages paid", "भुगतान किया गया न्यूनतम वेतन", "ಪಾವತಿಸಿದ ಕನಿಷ್ಠ ವೇತನ", "வழங்கப்பட்ட குறைந்தபட்ச ஊதியம்"),
              ("EP", "EO", "WP", "WO"), ("EQ_MIN", "MORE_MIN"), "HR", ("202-1",), xbrl="DetailsOfMinimumWagesPaidToEmployeesAndWorkers"),
    _median(),
    _wages(),
    _counts("P5E6", "C.P5.E6", "P5", _t("Complaints on human rights issues", "मानवाधिकार मुद्दों पर शिकायतें", "ಮಾನವ ಹಕ್ಕುಗಳ ವಿಷಯಗಳ ದೂರುಗಳು",
                                        "மனித உரிமைப் பிரச்சினைகள் குறித்த புகார்கள்"),
            ("SH", "DISC", "CHILD", "FORCED", "WAGES", "OTHER_HR"), ("FILED", "PENDING", "RESOLVED"), "HR", ("406-1", "408-1", "409-1"),
            reuse={("SH", "FILED"): "POSH_COMPLAINTS"}, xbrl="NumberOfComplaintsOnHumanRightsIssues"),
    _counts("P5E7", "C.P5.E7", "P5", _t("Complaints under the POSH Act", "POSH अधिनियम के तहत शिकायतें", "POSH ಕಾಯ್ದೆಯಡಿ ದೂರುಗಳು",
                                        "POSH சட்டத்தின் கீழ் புகார்கள்"),
            ("UPHELD",), ("NO",), "HR", (), reuse={("UPHELD", "NO"): "POSH_UPHELD"}),
    # ── P7, P8, P9 ──
    _counts("P7E1", "C.P7.E1", "P7", _t("Trade associations and political contributions", "व्यापार संघ और राजनीतिक योगदान",
                                        "ವ್ಯಾಪಾರ ಸಂಘಗಳು ಮತ್ತು ರಾಜಕೀಯ ದೇಣಿಗೆ", "வர்த்தகச் சங்கங்கள், அரசியல் நன்கொடைகள்"),
            ("ASSOC", "POLCON"), ("VALUE",), "LEGAL", ("2-28", "415-1"), units={"POLCON": "INR"},
            xbrl="NumberOfAffiliationsWithTradeAndIndustryChambersOrAssociations"),
    _csr(),
    _counts("P9E3", "C.P9.E3", "P9", _t("Consumer complaints", "उपभोक्ता शिकायतें", "ಗ್ರಾಹಕರ ದೂರುಗಳು", "நுகர்வோர் புகார்கள்"),
            ("DP", "ADV", "CYBER", "ESSENTIAL", "RTP", "UTP", "OTHER"), ("RECEIVED", "PENDING"), "CUSTOMER", ("418-1",),
            xbrl="ConsumerComplaintsInRespectOfDataPrivacyAdvertisingCyberSecurityAndOthers"),
    _yes_no("P9E5", "C.P9.E5", "P9", _t("Cyber security and data privacy policy", "साइबर सुरक्षा और डेटा गोपनीयता नीति",
                                        "ಸೈಬರ್ ಭದ್ರತೆ ಮತ್ತು ದತ್ತಾಂಶ ಗೌಪ್ಯತೆ ನೀತಿ", "இணையப் பாதுகாப்பு, தரவுத் தனியுரிமைக் கொள்கை"),
            ("CYBER_POLICY",), "CUSTOMER", ("418-1",)),
    _counts("P9E7", "C.P9.E7", "P9", _t("Data breaches", "डेटा उल्लंघन", "ದತ್ತಾಂಶ ಉಲ್ಲಂಘನೆ", "தரவு மீறல்கள்"),
            ("BREACHES", "BREACH_PII"), ("VALUE",), "CUSTOMER", ("418-1",), reuse={("BREACHES", "VALUE"): "DATA_BREACHES_COUNT"},
            units={"BREACH_PII": "%"}),
]
TABLE_BY_KEY = {t.key: t for t in TABLES}
TABLE_BY_BRSR = {t.brsr: t for t in TABLES}
PRINCIPLES = [("A", "Section A — workforce"), ("P1", "Principle 1 — ethics and transparency"), ("P3", "Principle 3 — employee well-being"),
              ("P5", "Principle 5 — human rights"), ("P7", "Principle 7 — public policy"), ("P8", "Principle 8 — inclusive growth"),
              ("P9", "Principle 9 — consumers")]

# Metrics the ledger already had: used by a table, not defined again here.
EXISTING = {"HC_EMP_PERM_M", "HC_EMP_PERM_F", "HC_WRK_PERM_M", "HC_WRK_PERM_F", "HC_WRK_CONTRACT_M", "HC_WRK_CONTRACT_F",
            "POSH_COMPLAINTS", "POSH_UPHELD", "WAGES_FEMALE_INR", "WAGES_TOTAL_INR", "DATA_BREACHES_COUNT"}
# New metrics a table reuses under a plain name (not S_…)
_NAMED = {"HC_EMP_OTHER_M": ("EO", "M"), "HC_EMP_OTHER_F": ("EO", "F")}


# ── what the rest of the portal reads ───────────────────────────────────────
@dataclass(frozen=True)
class Input:
    code: str
    name: Tx
    unit: str
    agg: str
    table: str | None  # None: a feed metric
    frequency: str
    owner: str


def _drop_value(col_key: str) -> bool:
    return col_key in ("VALUE", "YN", "NO")


def _inputs() -> dict[str, Input]:
    out: dict[str, Input] = {}
    for t in TABLES:
        cols = {c.key: c for c in t.cols}
        for (r, c), cell in t.cells.items():
            if cell.op != "IN" or cell.code in out:
                continue
            row_label = dict(t.rows)[r]
            name = lab(t.title, row_label) if _drop_value(c) else lab(t.title, row_label, cols[c].label)
            out[cell.code] = Input(cell.code, name, cell.unit, cell.agg, t.key, "ANNUAL", t.owner)
    for code, en, hi, kn, ta, unit in FEED_METRICS:
        out[code] = Input(code, (en, hi, kn, ta), unit, "SUM", None, "MONTHLY", "SAFETY")
    return out


INPUTS = _inputs()


_HIDDEN_LABELS: dict[str, Tx] = {
    "S_P3E11_MH_EMP": lab(("Hours worked", "कार्य-घंटे", "ಕೆಲಸದ ಗಂಟೆಗಳು", "பணி நேரம்"), "EMP"),
    "S_P3E11_MH_WRK": lab(("Hours worked", "कार्य-घंटे", "ಕೆಲಸದ ಗಂಟೆಗಳು", "பணி நேரம்"), "WRK"),
    "S_A20_EP_LT": lab("EP", "LEAVERS", "T"),
    "S_A20_WP_LT": lab("WP", "LEAVERS", "T"),
}


def _derived() -> list[tuple[Cell, str, Tx]]:
    """Every worked-out cell once, each after the cells it is worked out from. (cell, table key, label)"""
    found: dict[str, tuple[Cell, str, Tx]] = {}
    for t in TABLES:
        cols = {c.key: c for c in t.cols}
        rows = dict(t.rows)
        for (r, c), cell in t.cells.items():
            if cell.op in ("SUM", "PCT", "LTIFR"):
                found.setdefault(cell.code, (cell, t.key, lab(rows[r]) if _drop_value(c) else lab(rows[r], cols[c].label)))
        for cell in t.hidden:
            found.setdefault(cell.code, (cell, t.key, _HIDDEN_LABELS.get(cell.code, (cell.code,) * 4)))
    order: list[tuple[Cell, str, Tx]] = []
    done: set[str] = set()

    def visit(code: str, path: tuple[str, ...] = ()) -> None:
        if code in done or code not in found:
            return
        if code in path:
            raise ValueError(f"Cycle in the social catalogue at {code}")
        for a in found[code][0].args:
            visit(a, (*path, code))
        done.add(code)
        order.append(found[code])

    for code in found:
        visit(code)
    return order


DERIVED = _derived()
DERIVED_CODES = {c.code for c, _, _ in DERIVED}
DERIVED_BY_CODE = {c.code: c for c, _, _ in DERIVED}


def metric_rows(start: int = 300) -> list[dict]:
    """The new metrics, in ``catalog.METRICS`` form."""
    rows = []
    for i, m in enumerate(v for v in INPUTS.values() if v.code not in EXISTING):
        corp = m.frequency == "ANNUAL"
        rows.append({"code": m.code, "name": m.name[0], "nameHi": m.name[1], "nameKn": m.name[2], "nameTa": m.name[3], "unit": m.unit,
                     "dimension": "GOV" if m.owner in ("LEGAL", "CUSTOMER") else "SOCIAL",
                     "category": "SAFETY" if m.owner == "SAFETY" else ("GOVERNANCE" if m.owner in ("LEGAL", "CUSTOMER") else m.owner),
                     "frequency": m.frequency, "siteScope": "CORPORATE" if corp else "SITE", "ownerFunction": m.owner,
                     "evidenceRequired": False, "sortOrder": start + i, "aggregation": "LAST" if m.agg == "LAST" else "SUM"})
    return rows


def result_codes() -> dict[str, tuple[str, str, str]]:
    """Result code -> (label, unit, group) for every entered and worked-out cell."""
    out: dict[str, tuple[str, str, str]] = {}
    for m in INPUTS.values():
        out[m.code] = (m.name[0], m.unit, "SOCIAL")
    for cell, key, label in DERIVED:
        t = TABLE_BY_KEY[key]
        out[cell.code] = (f"{t.title[0]} – {label[0]}", cell.unit, "SOCIAL")
    return out


def report_codes(t: Table) -> list[str]:
    """The figures a table shows in the report, in reading order."""
    seen: list[str] = []
    for r, _ in t.rows:
        for c in t.cols:
            cell = t.cell(r, c.key)
            if c.report and cell and cell.code not in seen:
                seen.append(cell.code)
    return seen


def layout(t: Table, lang: str = "en", *, form: bool = False) -> dict:
    """Rows and columns of a table, each cell its code: the report shows report columns, the form form columns."""
    cols = [c for c in t.cols if (c.form if form else c.report)]
    rows = []
    for r, label in t.rows:
        cells = {}
        for c in cols:
            cell = t.cell(r, c.key)
            if cell:
                cells[c.key] = {"code": cell.code, "op": cell.op, "unit": cell.unit,
                                "editable": form and cell.op == "IN" and t.feed is None}
        rows.append({"key": r, "label": pick(label, lang), "cells": cells})
    return {"key": t.key, "brsr": t.brsr, "principle": t.principle, "title": pick(t.title, lang), "owner": t.owner, "gri": list(t.gri),
            "indicator": t.indicator, "feed": t.feed, "note": pick(t.note, lang) if t.note else None,
            "cols": [{"key": c.key, "label": pick(c.label, lang)} for c in cols], "rows": rows}


# GRI disclosures the tables answer that the framework catalogue did not list yet
GRI_TITLES = {
    "2-8": "Workers who are not employees", "2-15": "Conflicts of interest", "2-25": "Processes to remediate negative impacts",
    "2-28": "Membership associations", "201-3": "Defined benefit plan obligations and other retirement plans",
    "202-1": "Ratios of standard entry level wage by gender compared to local minimum wage", "205-1": "Operations assessed for risks related to corruption",
    "205-2": "Communication and training about anti-corruption policies and procedures", "205-3": "Confirmed incidents of corruption and actions taken",
    "401-2": "Benefits provided to full-time employees", "401-3": "Parental leave", "403-1": "Occupational health and safety management system",
    "403-2": "Hazard identification, risk assessment, and incident investigation", "403-5": "Worker training on occupational health and safety",
    "404-1": "Average hours of training per year per employee", "404-2": "Programs for upgrading employee skills",
    "404-3": "Percentage of employees receiving regular performance and career development reviews", "406-1": "Incidents of discrimination and corrective actions taken",
    "408-1": "Operations and suppliers at significant risk for incidents of child labor",
    "409-1": "Operations and suppliers at significant risk for incidents of forced or compulsory labor", "413-1": "Operations with local community engagement, impact assessments, and development programs",
    "415-1": "Political contributions", "418-1": "Substantiated complaints concerning breaches of customer privacy and losses of customer data",
}


def evaluate(values: dict[str, float | None], ids: dict[str, list[str]] | None = None) -> dict[str, tuple[float | None, list[str], str | None, str]]:
    """Work out every derived cell from the given figures. code -> (value, input record ids, note, formula).

    Shared by the engine (approved figures) and the form preview (what has been entered so far)."""
    from app.services import frequency_rates

    ids = ids or {}
    vals = dict(values)
    srcs = {k: list(v) for k, v in ids.items()}
    out: dict[str, tuple[float | None, list[str], str | None, str]] = {}
    for cell, _key, _label in DERIVED:
        args = [vals.get(a) for a in cell.args]
        src = sorted({i for a in cell.args for i in srcs.get(a, [])})
        missing = [a for a, v in zip(cell.args, args) if v is None]
        value: float | None = None
        note: str | None = None
        if cell.op == "SUM":
            formula = " + ".join(cell.args)
            if missing:
                note = "Cannot be computed — not every part has been reported."
            else:
                value = round(sum(args), 6)
        elif cell.op == "PCT":
            formula = f"{cell.args[0]} ÷ {cell.args[1]} × 100"
            if missing:
                note = "Cannot be computed — not every part has been reported."
            elif not args[1]:
                note = "Cannot be computed — the total is zero."
            else:
                value = round(args[0] * 100.0 / args[1], 6)
        else:  # LTIFR
            formula = f"({cell.args[0]} + {cell.args[1]}) × 1,000,000 ÷ {cell.args[2]}"
            if args[2] is None:
                note = "Cannot be computed — hours worked not reported."
            else:
                value = frequency_rates.ltifr(lti=int(args[0] or 0), fatalities=int(args[1] or 0), exposure_hours=args[2] or None)
                if value is None:
                    note = "Cannot be computed — no hours worked."
        vals[cell.code], srcs[cell.code] = value, src
        out[cell.code] = (value, src, note, formula)
    return out
