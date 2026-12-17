from pathlib import Path
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "demo" / "demo_untagged_worksheet.pdf"
OUT.parent.mkdir(parents=True, exist_ok=True)

c = canvas.Canvas(str(OUT), pagesize=letter)
width, height = letter
c.setTitle("Demo Untagged Educational Worksheet")
c.setAuthor("Automatic PDF Tagging MVP Demo")

c.setFont("Helvetica-Bold", 22)
c.drawString(60, height - 70, "Unit 1 - My Family")

c.setFont("Helvetica-Bold", 16)
c.drawString(60, height - 112, "Vocabulary Practice")

c.setFont("Helvetica", 11)
c.drawString(60, height - 145, "Read the words and complete the sentences.")
c.drawString(60, height - 172, "My family has a mother, a father, and two children.")
c.drawString(60, height - 188, "We spend time together every weekend.")

c.setFont("Helvetica-Bold", 13)
c.drawString(60, height - 235, "Complete the sentences")
c.setFont("Helvetica", 11)
c.drawString(60, height - 260, "1. My mother is ______ years old.")
c.drawString(60, height - 282, "2. My father likes ______.")
c.drawString(60, height - 304, "3. My best friend is ______!")

c.setFont("Helvetica-Bold", 13)
c.drawString(60, height - 355, "Match the following")
c.setFont("Helvetica", 11)
c.drawString(60, height - 380, "A. mother                 1. male parent")
c.drawString(60, height - 402, "B. father                  2. female parent")

c.setFont("Helvetica", 9)
c.setFillColorRGB(0.45, 0.48, 0.52)
c.drawString(60, 34, "Demo page for local layout and tagging-plan analysis only.")
c.save()
print(OUT)
