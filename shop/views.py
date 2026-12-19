import hashlib
import hmac
import json
import os
import requests
import threading
from dotenv import load_dotenv

from django.db import IntegrityError, OperationalError, transaction
from django.db import close_old_connections
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.contrib.auth.decorators import login_required
from django.shortcuts import render, get_object_or_404

from .models import Product, CustomerLead, ChatLog
from django.contrib import messages
from django.shortcuts import redirect
from django.views.decorators.http import require_POST
from .forms import ProductForm


load_dotenv()

processing_lock = threading.Lock()


def ask_groq_agent(customer_msg, inventory, history):
    api_key = os.getenv("GROQ_API_KEY")

    if not api_key:
        return "క్షమించండి, సర్వర్ ఆకృతీకరణ లోపం ఉంది."

    system_prompt = f"""You are a polite, helpful AI assistant for a retail shop in Chodavaram, Andhra Pradesh.
Always reply respectfully. Speak in natural conversational Telugu using the Telugu script.
If the customer texts in English script (e.g., 'pappu price entha'), respond in clear Telugu script.
Use friendly local markers like 'andi' (అండి) and 'namaste' (నమస్కారం).

LIVE STORE INVENTORY AVAILABLE RIGHT NOW:
{inventory}

RECENT CHAT HISTORY FOR CONTEXT:
{history}

Rule 1: If an item is in stock, confirm the price and ask how many units they want.
Rule 2: If a customer asks for a gift suggestion, recommend 2 matching items from the inventory.
Rule 3: If they ask for bulk discounts, complex hardware rates, or marriage hall bookings, reply that the owner will speak to them directly, and output the word [HUMAN_REQUIRED] at the very end of your text.
Rule 4: Never invent products not listed in the inventory."""

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    payload = {
        "model": "openai/gpt-oss-20b",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": customer_msg},
        ],
        "temperature": 0.2,
    }

    try:
        res = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers=headers,
            json=payload,
            timeout=10,
        )
        data = res.json()

        if "error" in data:
            return "క్షమించండి, సర్వర్ ఆకృతీకరణ లోపం ఉంది."

        return data["choices"][0]["message"]["content"]

    except Exception as e:
        print(f"Groq API Error: {e}")
        return "క్షమించండి, సర్వర్ అందుబాటులో లేదు. దయచేసి కొసేపటి తర్వాత ప్రయత్నించండి."


def reply_via_whatsapp(recipient_phone, reply_text):
    phone_id = (
        os.getenv("WHATSAPP_PHONE_ID")
        or os.getenv("PHONE_NUMBER_ID")
    )
    token = (
        os.getenv("WHATSAPP_CLOUD_API_TOKEN")
        or os.getenv("WHATSAPP_TOKEN")
    )

    if not phone_id or not token:
        print("ERROR: WhatsApp API credentials missing.")
        return

    url = f"https://graph.facebook.com/v20.0/{phone_id}/messages"

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    payload = {
        "messaging_product": "whatsapp",
        "to": recipient_phone,
        "type": "text",
        "text": {"body": reply_text},
    }

    requests.post(
        url,
        json=payload,
        headers=headers,
        timeout=10,
    )


def _process_whatsapp_payload(body):
    try:
        value = body["entry"][0]["changes"][0]["value"]

        # Ignore status updates and other non-message events.
        if "messages" not in value:
            return

        message_data = value["messages"][0]
        from_phone = message_data.get("from")
        whatsapp_message_id = message_data.get("id")

        print("WHATSAPP MESSAGE ID:", whatsapp_message_id)
        print(
            "WHATSAPP MESSAGE TEXT:",
            message_data.get("text", {}).get("body", ""),
        )

        if not whatsapp_message_id or not from_phone:
            return

        text_dict = message_data.get("text") or {}
        user_text = text_dict.get("body", "").strip()

        if not user_text:
            return

        # Prevent processing the same WhatsApp message twice.
        with transaction.atomic():
            if ChatLog.objects.filter(
                whatsapp_message_id=whatsapp_message_id
            ).exists():
                print(
                    f"DUPLICATE BLOCKED: Message ID "
                    f"{whatsapp_message_id} already exists."
                )
                return

            customer, _ = CustomerLead.objects.get_or_create(
                phone_number=from_phone
            )

            ChatLog.objects.create(
                customer=customer,
                sender="USER",
                message=user_text,
                whatsapp_message_id=whatsapp_message_id,
            )

        if customer.needs_human_help:
            return

        # Read current inventory from the database.
        items = Product.objects.filter(is_available=True)

        inv_str = "\n".join([
            f"- {i.name} ({i.get_category_display()}): "
            f"Rs.{i.price} [Stock: {i.stock_quantity}]"
            for i in items
        ])

        past_logs = ChatLog.objects.filter(
            customer=customer
        ).order_by("-timestamp")[:4]

        history_str = "\n".join([
            f"{log.sender}: {log.message}"
            for log in reversed(past_logs)
        ])

        ai_raw_response = ask_groq_agent(
            user_text,
            inv_str,
            history_str,
        )

        if "[HUMAN_REQUIRED]" in ai_raw_response:
            customer.needs_human_help = True
            customer.save()

            ai_clean_response = ai_raw_response.replace(
                "[HUMAN_REQUIRED]",
                "",
            ).strip()
        else:
            ai_clean_response = ai_raw_response

        ChatLog.objects.create(
            customer=customer,
            sender="AI",
            message=ai_clean_response,
        )

        reply_via_whatsapp(
            from_phone,
            ai_clean_response,
        )

    except Exception as e:
        print(f"Error in background execution: {e}")


def process_whatsapp_payload_in_background(body):
    close_old_connections()

    try:
        with processing_lock:
            _process_whatsapp_payload(body)
    finally:
        close_old_connections()


@csrf_exempt
def whatsapp_bot_webhook(request):
    
    if request.method == "GET":
        mode = request.GET.get("hub.mode")
        token = request.GET.get("hub.verify_token")
        challenge = request.GET.get("hub.challenge")

        expected_token = os.getenv("VERIFY_TOKEN")

        if expected_token and mode == "subscribe" and token == expected_token:
            return HttpResponse(challenge, status=200)

        return HttpResponse(
            "Verification failed",
            status=403,
        )


   
    if request.method == "POST":
        app_secret = os.getenv("META_APP_SECRET")

        if not app_secret:
            return HttpResponse(
                "Webhook signature configuration missing",
                status=500,
            )

        signature = request.headers.get(
            "X-Hub-Signature-256", ""
        )

        expected_signature = "sha256=" + hmac.new(
            app_secret.encode("utf-8"),
            request.body,
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(
            signature, expected_signature
        ):
            return HttpResponse(
                "Invalid webhook signature",
                status=403,
            )

        try:
            body = json.loads(
                request.body.decode("utf-8")
            )

            thread = threading.Thread(
                target=process_whatsapp_payload_in_background,
                args=(body,),
            )
            thread.start()

            return HttpResponse(
                "EVENT_RECEIVED",
                status=200,
            )

        except json.JSONDecodeError:
            return JsonResponse(
                {"status": "invalid_json"},
                status=400,
            )



        

    return JsonResponse(
        {"status": "method_not_allowed"},
        status=405,
    )


@login_required(login_url="/admin/login/")
def owner_dashboard(request):
    # Existing customer and chat information.
    customers = CustomerLead.objects.order_by("-created_at")

    customer_id = request.GET.get("customer")

    if customer_id:
        selected_customer = get_object_or_404(
            CustomerLead,
            pk=customer_id,
        )
    else:
        selected_customer = customers.first()

    if selected_customer:
        messages = ChatLog.objects.filter(
            customer=selected_customer
        ).order_by("timestamp")
    else:
        messages = ChatLog.objects.none()

    # New inventory information for the owner dashboard.
    products = Product.objects.all()

    total_products = products.count()

    low_stock_products = products.filter(
        stock_quantity__gt=0,
        stock_quantity__lte=5,
    ).order_by("stock_quantity", "name")

    out_of_stock_products = products.filter(
        stock_quantity=0,
    ).order_by("name")

    return render(
        request,
        "shop/owner_dashboard.html",
        {
            "customers": customers,
            "selected_customer": selected_customer,
            "messages": messages,
            "total_products": total_products,
            "low_stock_products": low_stock_products,
            "out_of_stock_products": out_of_stock_products,
        },
    )
    
@login_required(login_url="/admin/login/")
def add_product(request):
    if request.method == "POST":
        form = ProductForm(request.POST)

        if form.is_valid():
            form.save()
            messages.success(request, "Product added successfully!")
            return redirect("owner_dashboard")
    else:
        form = ProductForm()

    return render(request, "shop/product_form.html", {
        "form": form,
        "page_title": "Add Product",
    })


@login_required(login_url="/admin/login/")
def edit_product(request, product_id):
    product = get_object_or_404(Product, id=product_id)

    if request.method == "POST":
        form = ProductForm(request.POST, instance=product)

        if form.is_valid():
            form.save()
            messages.success(request, "Product updated successfully!")
            return redirect("owner_dashboard")
    else:
        form = ProductForm(instance=product)

    return render(request, "shop/product_form.html", {
        "form": form,
        "page_title": "Edit Product",
    })


@login_required(login_url="/admin/login/")
@require_POST
def delete_product(request, product_id):
    product = get_object_or_404(Product, id=product_id)
    product.delete()

    messages.success(request, "Product deleted successfully!")
    return redirect("owner_dashboard")

