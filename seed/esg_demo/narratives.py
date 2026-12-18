"""Narrative disclosures of the sample company for one financial year: plain statements of what a
garment maker of this kind does, with no placeholder left in them. Figures stay in the figure tables."""

from __future__ import annotations


def texts(company: str, fy: str, units: int, states: str) -> dict[str, str]:
    return {
        "NARR.A.PRODUCTS": f"{company} designs and manufactures innerwear and athleisure garments at {units} units in {states}, and sells "
                           "them in India through distributors, large-format retail and its own online store, and abroad to brand customers.",
        "NARR.B.POLICY": "The board has adopted a policy for each of the nine principles of the National Guidelines on Responsible Business "
                         "Conduct. Each policy names its owner, is reviewed every year and applies to all units and offices; the policies "
                         "on the environment, human rights and the code of conduct also bind suppliers through the supplier code.",
        "NARR.B.GOVERNANCE": "The Risk Management and Sustainability Committee of the board oversees the policies and the ESG targets and "
                             "meets every quarter. The Head of Sustainability reports to the Chief Financial Officer and presents the "
                             f"quarterly ESG performance pack to the committee. This report for {fy} was reviewed by the committee before "
                             "the board approved it.",
        "NARR.P1": "The code of conduct and the anti-bribery policy apply to every employee and director. Every employee completes the code "
                   "of conduct course each year. Concerns can be raised in confidence through the whistle-blower line, which reports to the "
                   "Audit Committee.",
        "NARR.P2": "Products are made to the restricted substances requirements of each brand customer. Fabric cuttings are sold to "
                   "authorised recyclers, and plastic packaging placed on the market is covered by the company's EPR registration.",
        "NARR.P2.EPR": "The company is registered as a brand owner under the Plastic Waste Management Rules. Its EPR obligation for "
                       "plastic packaging is met through certificates from registered plastic waste processors; the quantities are in "
                       "the waste figures.",
        "NARR.P3": "All workers are covered by health insurance and the statutory benefits. Each unit runs a crèche and a first-aid room, "
                   "and has a safety committee with worker representatives that meets every month.",
        "NARR.P4": "Workers, customers, suppliers, the communities around the units, investors and regulators are the key stakeholder "
                   "groups. The material topics come from a double materiality assessment that surveyed internal and external stakeholders.",
        "NARR.P5": "The human rights policy covers the company's own operations and its suppliers. Each unit has an internal committee "
                   "under the POSH Act and a grievance committee; grievances and their resolution are reported in the social tables.",
        "NARR.P6": "Environmental performance is managed unit by unit against the targets of the net-zero, water and zero-waste missions. "
                   "Energy, water, waste and emissions are recorded monthly from bills, meters and manifests and checked before each "
                   "month is locked.",
        "NARR.P6.ZLD": "Unit 04 runs a zero liquid discharge plant and reuses the recovered water in its processes. Units 11 and 13 "
                       "treat their process effluent in their own plants and discharge it under their consent to operate; the other "
                       "units send domestic effluent to the town sewer.",
        "NARR.P6.REDUCTION": "Projects in the year included rooftop solar at four units, solar open-access supply to Units 03 and 10, variable "
                             "frequency drives on the effluent plant blowers and a compressed-air leak programme. Savings are counted "
                             "only after they are validated against meter readings.",
        "NARR.P7": "The company is a member of its state and national industry associations and engages with regulators only through "
                   "them. It made no political contributions.",
        "NARR.P7.POLICY": "Positions taken through industry associations in the year concerned the textile PLI scheme, EPR for plastic "
                          "packaging and the labour codes.",
        "NARR.P8": "The units are in small towns, and most of the workforce comes from the surrounding villages. CSR spending goes to "
                   "skilling for women, school sanitation and community water projects near the units.",
        "NARR.P9": "Consumer complaints are received through the website, the customer care line and retail partners, and each is "
                   "tracked to closure. Product labels carry care, fibre content and size information as required.",
        "NARR.VALUE_CHAIN": "The company reports these value chain disclosures voluntarily, for the partners that make up 2% or more of "
                            "its purchases. Figures come from the partners' own answers to the supplier questionnaire, checked against "
                            "site audits where the company has audited the partner.",
        "NARR.CHEMISTRY": "Each unit's chemical inventory is screened against the company's restricted substances list (RSL) and "
                          "manufacturing restricted substances list (MRSL) when a product is bought and again every quarter. "
                          "Wastewater is tested every quarter for the conventional parameters, and an exceedance opens a corrective action.",
        "NARR.CLIMATE": "A screening of flood, heat and water-stress hazards at every unit under two climate scenarios identified water "
                        "stress at the Tamil Nadu units as the most significant physical risk to 2030.",
        "NARR.TARGETS": "The company aims to cut absolute Scope 1 and 2 emissions by 42% by FY 2029-30 from its first reported year and to "
                        "reach net zero in its own operations by 2045, mainly through renewable electricity and efficiency.",
    }
