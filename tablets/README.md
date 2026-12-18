# MediStock

## Login and logout demo

Open `/login` for the UI-only login demo. Submitting the form returns to the dashboard without sending or saving credentials. The account menu includes **Login demo** and **Log out**; logout clears the demo session and returns to `/login`. This is presentation behavior only and does not authenticate visitors; connect a real authentication API before treating it as access control.

## Navigation layout

The desktop workspace uses a floating left navigation panel with rounded corners. It includes quick actions for recording stock updates, dispensing medicine, and adding medicine. On narrow screens, it becomes a slide-out menu.

## Public access

The login flow is disabled. Anyone who can reach the site can view the inventory and use its write actions, including adding, editing, dispensing, and deleting records. Do not use this mode with confidential or real patient/pharmacy data. To restore access controls, reinstate the authentication checks before deploying publicly.

A server-rendered Flask inventory application with responsive HTML/CSS and vanilla JavaScript. The workspace starts empty and displays only medicines entered by the user or stored in DynamoDB. Configure AWS for persistent shared records.

## Local development

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Set FLASK_SECRET_KEY to a random value for production.
flask --app app run
```

Open http://127.0.0.1:5000. No account setup is required. Local inventory records are kept in process memory. Set `FLASK_ENV=production` to enable secure session cookies (requires HTTPS).

## Features

- Dashboard summary, movement visualization, stock breakdown, alerts and activity.
- Inventory table with search, sort, category/status/supplier/expiry filters, pagination, selection and CSV export.
- Medicine create/edit/delete, view details and movement history, stock received/dispensed/adjusted with validation.
- Responsive sidebar, mobile drawer, notifications and settings surfaces.
- Public visitor sessions with CSRF checks for browser write requests. Staff account management remains unavailable while sign-in is disabled.
- Server-side validation, session cookies marked HttpOnly/SameSite, environment configuration, and logging.

The stock movement chart is drawn from recorded movements. Inventory value displays as not tracked because the medicine form does not collect unit cost. Without AWS configuration, local accounts, inventory and activity are stored in process memory and clear when the server restarts. Inventory and Low Stock views apply separate filters: Low Stock uses quantity versus threshold, while Expiring Soon uses the expiry warning window. Changing views clears the previous date filter. All inventory pages and APIs are accessible to visitors. Staff account management and sign-in are disabled in this public mode.

## Dispensing and history

The dispense dialog uses the provided medicine photo as a dimmed, softly blurred background. The dashboard includes a Dispense Medicine flow and Dispense History page. Each dispense validates the customer name and mobile number, Cash/UPI payment selection, medicine, whole-number quantity, date, remaining stock, and medicine expiry. The app records the selected payment type; it does not process UPI payments. The server reduces stock and writes the history row together in a DynamoDB `TransactWriteItems` transaction. Local mode protects stock and history updates with a process lock. A request ID prevents a repeated confirmation from applying twice.

Create one new DynamoDB table for the required dispense history (the existing medicines table is reused). Use `id` (String) as its partition key:

```sh
aws dynamodb create-table --table-name medistock-dispenses \
  --attribute-definitions AttributeName=id,AttributeType=S \
  --key-schema AttributeName=id,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST --region "$AWS_REGION"
```

History records store medicine ID/name, customer name and mobile number, payment method (Cash or UPI), quantity, unit, dispense date, public visitor and creation timestamp. The history view uses a table scan for now; add a date index when volume requires it.

## DynamoDB setup

Set `LOCAL_MODE=false`, `AWS_REGION`, and `DYNAMODB_TABLE=medistock-medicines`. The app accesses AWS through the SDK default credential chain, which on EC2 should resolve to the attached instance profile. It never accepts AWS credentials from the browser. Create a table with partition key `id` (String); records include the medicine fields plus timestamps. The app currently scans this table for list/filter operations and performs put/delete operations by `id`. Manual stock adjustments do not require a reason. For larger datasets, add GSIs and query-based filtering, pagination, conditional updates, and a dedicated movement/audit table before production use.

Example AWS CLI table creation:

```sh
aws dynamodb create-table --table-name medistock-medicines \
  --attribute-definitions AttributeName=id,AttributeType=S \
  --key-schema AttributeName=id,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST --region "$AWS_REGION"
```

## EC2 IAM policy example

Attach this policy to the EC2 instance role. Replace the region/account/table values with your own. This grants only the table operations used by the starter; do not put access keys in `.env`.

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": ["dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:Scan", "dynamodb:TransactWriteItems"],
    "Resource": ["arn:aws:dynamodb:us-west-2:123456789012:table/medistock-medicines", "arn:aws:dynamodb:us-west-2:123456789012:table/medistock-dispenses"]
  }, {
    "Effect": "Allow",
    "Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Scan"],
    "Resource": "arn:aws:dynamodb:us-west-2:123456789012:table/medistock-users"
  }, {
    "Effect": "Allow",
    "Action": ["dynamodb:Scan", "dynamodb:GetItem"],
    "Resource": "arn:aws:dynamodb:us-west-2:123456789012:table/medistock-dispenses"
  }, {
    "Effect": "Allow",
    "Action": ["sns:Publish"],
    "Resource": "arn:aws:sns:us-west-2:123456789012:medistock-low-stock"
  }]
}
```

## SNS email alerts

1. Create an SNS Standard topic (for example `medistock-low-stock`) in the same AWS region.
2. Subscribe approved pharmacy alert recipients using the `email` protocol and confirm each subscription from the AWS confirmation email.
3. Store the topic ARN in server environment as `SNS_TOPIC_ARN`; grant the EC2 role `sns:Publish` on that exact topic ARN.
4. Configure the warning period with `EXPIRY_WARNING_DAYS`.

**Alert rule:** alert once when an item first crosses into low or out-of-stock; suppress further email while it remains continuously below its threshold. Re-arm after quantity rises above its threshold. The app publishes SNS and stores `low_alert_active` on the medicine record to suppress repeats. If publishing fails, it logs the failure without credentials or medicine notes. Never log secrets.

## Render deployment

1. Push this project to a private Git repository and create a Render Web Service from it. Render detects the included `Procfile`; runtime is Python.
2. Add `FLASK_ENV=production`, a long random `FLASK_SECRET_KEY`, `LOCAL_MODE=false`, `AWS_REGION`, `DYNAMODB_TABLE`, `DYNAMODB_DISPENSE_TABLE`, `and `DYNAMODB_USERS_TABLE` in Render environment settings.
3. Render is outside EC2 and cannot use an EC2 instance profile. Provide AWS credentials through Render secret environment variables (`AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`) for an IAM user or role restricted to the DynamoDB/SNS permissions above. Never commit these values or expose them in browser code. If your Render plan supports workload identity for AWS, prefer short-lived credentials.
4. Set the health check path to `/health`. Use a persistent DynamoDB table for inventory and dispense records; local mode is in-memory and clears on restart.

## EC2 deployment outline

1. Launch a supported Linux EC2 instance, attach the least-privilege instance profile, and restrict inbound access to HTTPS through a load balancer or reverse proxy.
2. Install Python, create a virtual environment, install `requirements.txt`, and copy the application and environment configuration. Set a strong random `FLASK_SECRET_KEY`, `FLASK_ENV=production`, `LOCAL_MODE=false`, AWS region, and medicine/history table names.
3. Run Flask behind a production WSGI server such as Gunicorn and a TLS reverse proxy. Keep `.env` readable only by the service account; do not commit it.
4. Configure health monitoring at `/health`, backups, log rotation, and operational access controls.

Staff account features are unavailable while the app is in public mode.

## Data model

`medistock-medicines`: partition key `id` (String). `medistock-dispenses`: partition key `id` (String), one record per confirmed dispense. Attributes: name, generic, category, batch, quantity (Number), unit, threshold (Number), expiry (ISO date), supplier, location, notes, created, updated. `medistock-users`: partition key `username` (String), with display_name, password_hash, role, active, provisioned_by, created. Suggested production additions: `GSI1PK=SUPPLIER#<name>`, `GSI1SK=<name>#<id>`, `GSI2PK=STATUS#<status>`, durable stock-movement and notification tables, actor identity, and optimistic-lock version.

## Configuration

See [.env.example](.env.example). `LOCAL_MODE=true` starts the app without AWS; local records are temporary. Set `LOCAL_MODE=false` and configure AWS for shared, persistent inventory and dispense history. The app does not bundle credentials.
