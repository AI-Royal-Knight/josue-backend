import decimal
import json


def apply_supplier_quote_response(quotation, request):
    """Apply a supplier's quote response (prices, discounts, comments, per-line files).

    Shared between the public token endpoint and the authenticated supplier portal endpoint.
    Raises ValueError when line_items JSON is invalid.
    """
    if "supplier_quote_pdf" in request.FILES:
        quotation.supplier_quote_pdf = request.FILES["supplier_quote_pdf"]
        quotation.save(update_fields=["supplier_quote_pdf"])

    line_items_data = request.data.get("line_items")
    if line_items_data:
        if isinstance(line_items_data, str):
            try:
                line_items_data = json.loads(line_items_data)
            except json.JSONDecodeError:
                raise ValueError("Invalid line_items JSON")

        if isinstance(line_items_data, list):
            for item_data in line_items_data:
                item_id = item_data.get("id")
                if item_id is None:
                    continue
                try:
                    line_item = quotation.line_items.get(id=item_id)
                except Exception:
                    continue

                fields_to_save = []

                if "supplier_price" in item_data:
                    raw_price = item_data.get("supplier_price")
                    if raw_price is None or str(raw_price).strip() == "":
                        line_item.supplier_price = None
                    else:
                        try:
                            line_item.supplier_price = decimal.Decimal(str(raw_price))
                        except (decimal.InvalidOperation, ValueError, TypeError):
                            pass
                    fields_to_save.append("supplier_price")

                if "discount" in item_data:
                    try:
                        discount = decimal.Decimal(str(item_data.get("discount") or 0))
                        if discount < 0:
                            discount = decimal.Decimal("0")
                        if discount > 100:
                            discount = decimal.Decimal("100")
                        line_item.discount = discount
                        fields_to_save.append("discount")
                    except (decimal.InvalidOperation, ValueError, TypeError):
                        pass

                if "supplier_comment" in item_data:
                    line_item.supplier_comment = str(item_data.get("supplier_comment") or "")
                    fields_to_save.append("supplier_comment")

                # Per-line attachment uploads: item_file_<id> (or line_item_file_<id>)
                uploaded = (
                    request.FILES.get(f"item_file_{item_id}")
                    or request.FILES.get(f"line_item_file_{item_id}")
                )
                if uploaded is not None:
                    line_item.supplier_attachment = uploaded
                    fields_to_save.append("supplier_attachment")

                if fields_to_save:
                    line_item.save(update_fields=list(set(fields_to_save)))

    # Recalculate quote_total from line items (supplier_price takes precedence over each)
    total = decimal.Decimal("0.0")
    has_supplier_price = False
    for item in quotation.line_items.all():
        if item.supplier_price is not None:
            has_supplier_price = True
        price = item.supplier_price if item.supplier_price is not None else item.each
        discount = item.discount or decimal.Decimal("0.0")
        qty = item.qty or decimal.Decimal("1.0")
        line_total = float(qty) * float(price) * (1.0 - (float(discount) / 100.0))
        total += decimal.Decimal(str(round(line_total, 2)))

    if has_supplier_price:
        quotation.quote_total = total
        quotation.save(update_fields=["quote_total"])

    return quotation
