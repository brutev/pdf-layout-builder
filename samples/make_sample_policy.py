#!/usr/bin/env python3
"""Draw a fictional motor insurance policy for the demo. Every detail is invented."""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT, LEFT, RIGHT = 1240, 1754, 70, 1170


def font(size):
    return ImageFont.load_default(size=size)


def main():
    page = Image.new("RGB", (WIDTH, HEIGHT), "white")
    draw = ImageDraw.Draw(page)
    draw.text((LEFT, 50), "Example General Insurance Company Limited", font=font(34), fill="black")
    draw.text((LEFT, 105), "MOTOR INSURANCE CERTIFICATE CUM POLICY SCHEDULE", font=font(25), fill="black")
    draw.text((LEFT, 145), "Private Car Package Policy", font=font(23), fill="black")
    draw.text((LEFT, 180), "SPECIMEN - fictional data for software demonstration", font=font(20), fill="black")
    y = 230

    def table(rows, widths, height=48, header=False):
        nonlocal y
        for index, row in enumerate(rows):
            x = LEFT
            for text, width in zip(row, widths):
                draw.rectangle((x, y, x + width, y + height), outline="black", width=2)
                draw.text((x + 10, y + 12), text, font=font(20), fill="black")
                x += width
            y += height
        y += 22

    def heading(text):
        nonlocal y
        draw.text((LEFT, y), text, font=font(24), fill="black")
        y += 38

    four = (230, 320, 230, 320)
    heading("Policy Details")
    table([
        ("Policy No", "DEMO/2025/000123", "Policy Issued On", "01/04/2025"),
        ("Period From", "01/04/2025", "Period To", "31/03/2026"),
        ("UIN", "DEMO000RP0000V01", "Geographical Area", "India"),
    ], four)
    heading("Insured Details")
    table([
        ("Insured Name", "ASHA SAMPLE", "Contact No.", "00000 00000"),
        ("Email", "asha@example.com", "Hypothecated With", "Nil"),
    ], four)
    table([("Insured Address", "12 Example Street, Demo Nagar, Sample City 000000")], (230, 870))
    heading("Particulars of Insured Vehicle")
    table([
        ("Registration No", "XX 00 XX 0000", "Make", "DEMO MOTORS"),
        ("Model", "EXAMPLE 1.2", "Mfg Year", "2024"),
        ("Chassis Number", "DEMOCHASSIS000001", "Engine Number", "DEMOENG00001"),
        ("Type of Body", "Hatchback", "Seating Capacity", "5"),
    ], four)
    heading("Schedule of Premium")
    table([
        ("Own Damage Premium", "4,200.00", "Third Party Premium", "3,400.00"),
        ("Net Premium", "7,600.00", "GST @ 18%", "1,368.00"),
        ("Total Premium", "8,968.00", "Vehicle IDV", "5,40,000"),
    ], four)
    heading("Nominee Details")
    table([("Nominee Name", "RAVI SAMPLE", "Relationship", "Spouse")], four)
    heading("Limitations as to Use")
    for line in (
        "The policy covers use of the vehicle for any purpose other than hire or reward,",
        "carriage of goods, organised racing, pace making and speed testing.",
    ):
        draw.text((LEFT, y), line, font=font(20), fill="black")
        y += 30
    output = Path(__file__).with_name("sample-policy.png")
    page.save(output)
    print(f"Wrote {output.name}, content ends at {y} of {HEIGHT}")


if __name__ == "__main__":
    main()
