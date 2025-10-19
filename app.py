import os
from datetime import date
from flask import Flask, render_template, redirect, url_for, request, flash, Response, send_file
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, login_user, login_required, logout_user, current_user, UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
import stripe, csv, io, tempfile
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.units import inch

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY','dev-secret-change-me')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///worksuite.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = True
app.config['REMEMBER_COOKIE_SECURE'] = True

# Stripe
stripe.api_key = os.environ.get('STRIPE_SECRET_KEY','')
STRIPE_PRICE_ID = os.environ.get('STRIPE_PRICE_ID','')
SUCCESS_URL = os.environ.get('STRIPE_SUCCESS_URL','http://localhost:5000/stripe/success')
CANCEL_URL  = os.environ.get('STRIPE_CANCEL_URL','http://localhost:5000/subscribe')

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'

# ---------- Models ----------
class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.Date, default=date.today)
    paid = db.Column(db.Boolean, default=False)
    industry = db.Column(db.String(100), default='General')
    currency = db.Column(db.String(10), default='USD')
    income_goal = db.Column(db.Float, default=5000.0)
    expense_goal = db.Column(db.Float, default=1500.0)
    tax_rate = db.Column(db.Float, default=0.20)
    billable_hours = db.Column(db.Integer, default=100)
    def set_password(self, pw): self.password_hash = generate_password_hash(pw)
    def check_password(self, pw): return check_password_hash(self.password_hash, pw)

class Income(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    dt = db.Column(db.Date, default=date.today)
    client = db.Column(db.String(255))
    amount = db.Column(db.Float, default=0.0)

class Expense(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    dt = db.Column(db.Date, default=date.today)
    category = db.Column(db.String(255))
    amount = db.Column(db.Float, default=0.0)

@login_manager.user_loader
def load_user(user_id): return User.query.get(int(user_id))

# ---------- Trial Gate ----------
def trial_expired(user):
    if user.paid: return False
    days = (date.today() - (user.created_at or date.today())).days
    return days > 7

def gate():
    return current_user.is_authenticated and trial_expired(current_user)

# ---------- Utilities ----------
def month_key(d): return d.strftime('%Y-%m')
def last_n_months(n=3):
    from datetime import date as d
    today = d.today(); y, m = today.year, today.month; out = []
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}"); m -= 1
        if m==0: m=12; y-=1
    return list(reversed(out))

def compute_health_score(user):
    incomes = Income.query.filter_by(user_id=user.id).all()
    expenses = Expense.query.filter_by(user_id=user.id).all()
    ti = sum(i.amount for i in incomes); te = sum(e.amount for e in expenses)
    profit_ratio = (ti - te)/te if te>0 else (1.0 if ti>0 else 0.0)
    months = last_n_months(3); mi = {m:0.0 for m in months}; me={m:0.0 for m in months}
    for i in incomes:
        mk = month_key(i.dt); 
        if mk in mi: mi[mk]+=i.amount
    for e in expenses:
        mk = month_key(e.dt);
        if mk in me: me[mk]+=e.amount
    vals = list(mi.values()); mean = sum(vals)/len(vals) if vals else 0
    var = sum((v-mean)**2 for v in vals)/len(vals) if vals else 0
    stdev = var**0.5; consistency = 1/(1+stdev) if stdev>=0 else 0.5
    target_sav = max(0.0,(user.income_goal-user.expense_goal)*3*0.2)
    actual_sav = max(0.0, ti-te)
    sav_ratio = min(1.5, actual_sav/target_sav) if target_sav>0 else 0.5
    exp_ok = 1.0 if te <= 0.8*(user.expense_goal*3) else 0.7
    raw = 40*profit_ratio + 25*consistency + 20*sav_ratio + 15*exp_ok
    score = int(max(0, min(100, round(raw))))
    status = "Thriving" if score>=71 else "Stable" if score>=41 else "Needs Attention"
    return score, status, (ti, te), mi, me

# ---------- Routes ----------
from flask import render_template

@app.route('/')
def home():
    if current_user.is_authenticated: return redirect(url_for('dashboard'))
    return render_template('home.html')

@app.route('/register', methods=['GET','POST'])
def register():
    industries = ['General','Design','Development','Marketing','Consulting','Photo/Video','Writing','Other']
    if request.method=='POST':
        email = request.form.get('email','').strip().lower()
        pw = request.form.get('password','')
        industry = request.form.get('industry','General')
        if not email or not pw: flash('Email and password required.','warning'); return redirect(url_for('register'))
        if User.query.filter_by(email=email).first(): flash('Email already registered.','warning'); return redirect(url_for('login'))
        u = User(email=email, industry=industry); u.set_password(pw); db.session.add(u); db.session.commit(); login_user(u)
        flash('Welcome to WorkSuite! Your 7‑day free trial has started.','success'); return redirect(url_for('dashboard'))
    return render_template('register.html', industries=industries)

@app.route('/login', methods=['GET','POST'])
def login():
    if request.method=='POST':
        email = request.form.get('email','').strip().lower(); pw = request.form.get('password','')
        u = User.query.filter_by(email=email).first()
        if u and u.check_password(pw): login_user(u); flash('Logged in.','success'); return redirect(url_for('dashboard'))
        flash('Invalid credentials.','danger')
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout(): logout_user(); flash('Logged out.','info'); return redirect(url_for('home'))

@app.route('/subscribe')
@login_required
def subscribe():
    if current_user.paid: return redirect(url_for('dashboard'))
    remaining = max(0, 7 - (date.today() - (current_user.created_at or date.today())).days)
    return render_template('subscribe.html', remaining=remaining, price_id=STRIPE_PRICE_ID)

@app.route('/stripe/checkout', methods=['POST'])
@login_required
def stripe_checkout():
    if current_user.paid: return redirect(url_for('dashboard'))
    if not stripe.api_key or not STRIPE_PRICE_ID:
        flash('Stripe not configured. Add STRIPE env vars.','warning'); return redirect(url_for('subscribe'))
    session = stripe.checkout.Session.create(
        mode='payment',
        line_items=[{'price': STRIPE_PRICE_ID, 'quantity': 1}],
        success_url=SUCCESS_URL,
        cancel_url=CANCEL_URL,
        metadata={'user_id': current_user.id}
    )
    return redirect(session.url, code=303)

@app.route('/stripe/success')
@login_required
def stripe_success():
    current_user.paid = True; db.session.commit()
    flash('Payment confirmed. Full access unlocked!','success')
    return redirect(url_for('dashboard'))

# ---- Main pages ----
@app.route('/dashboard')
@login_required
def dashboard():
    if gate(): return redirect(url_for('subscribe'))
    score, status, (ti, te), mi, me = compute_health_score(current_user)
    return render_template('dashboard.html', score=score, status=status, ti=ti, te=te, mi=mi, me=me, user=current_user)

@app.route('/track', methods=['GET','POST'])
@login_required
def track():
    if gate(): return redirect(url_for('subscribe'))
    tab = request.args.get('tab','income')
    if request.method=='POST':
        from datetime import datetime as dt
        if request.form.get('kind')=='income':
            db.session.add(Income(user_id=current_user.id, dt=dt.strptime(request.form.get('dt'), "%Y-%m-%d").date(),
                                  client=request.form.get('client','').strip(), amount=float(request.form.get('amount','0'))))
            db.session.commit(); flash('Income added.','success')
            return redirect(url_for('track', tab='income'))
        else:
            db.session.add(Expense(user_id=current_user.id, dt=dt.strptime(request.form.get('dt'), "%Y-%m-%d").date(),
                                   category=request.form.get('category','').strip(), amount=float(request.form.get('amount','0'))))
            db.session.commit(); flash('Expense added.','success')
            return redirect(url_for('track', tab='expenses'))
    incomes = Income.query.filter_by(user_id=current_user.id).order_by(Income.dt.desc()).all()
    expenses = Expense.query.filter_by(user_id=current_user.id).order_by(Expense.dt.desc()).all()
    return render_template('track.html', tab=tab, incomes=incomes, expenses=expenses)

@app.route('/income/delete/<int:item_id>')
@login_required
def delete_income(item_id):
    if gate(): return redirect(url_for('subscribe'))
    it = Income.query.get_or_404(item_id) 
    if it.user_id != current_user.id: flash('Not allowed.','danger'); return redirect(url_for('track', tab='income'))
    db.session.delete(it); db.session.commit(); flash('Income deleted.','info')
    return redirect(url_for('track', tab='income'))

@app.route('/expenses/delete/<int:item_id>')
@login_required
def delete_expense(item_id):
    if gate(): return redirect(url_for('subscribe'))
    it = Expense.query.get_or_404(item_id)
    if it.user_id != current_user.id: flash('Not allowed.','danger'); return redirect(url_for('track', tab='expenses'))
    db.session.delete(it); db.session.commit(); flash('Expense deleted.','info')
    return redirect(url_for('track', tab='expenses'))

@app.route('/pricing', methods=['GET','POST'])
@login_required
def pricing():
    if gate(): return redirect(url_for('subscribe'))
    suggested = projects_needed = monthly_savings = None
    if request.method=='POST':
        income_goal = float(request.form.get('income_goal', current_user.income_goal))
        expense_avg = float(request.form.get('expense_avg', current_user.expense_goal))
        tax_rate = float(request.form.get('tax_rate', current_user.tax_rate))
        hours = max(1, int(request.form.get('hours', current_user.billable_hours)))
        gross = (income_goal + expense_avg)*(1+tax_rate)
        suggested = round(gross/hours, 2)
        projects_needed = round(gross/1000, 1)
        monthly_savings = round(max(0.0, income_goal-expense_avg)*0.2, 2)
    return render_template('pricing.html', suggested=suggested, projects_needed=projects_needed, monthly_savings=monthly_savings, user=current_user)

# ---- Contracts ----
@app.route('/contracts', methods=['GET','POST'])
@login_required
def contracts():
    if gate(): return redirect(url_for('subscribe'))
    if request.method=='POST':
        client = request.form.get('client','').strip()
        project = request.form.get('project','').strip()
        scope = request.form.get('scope','').strip()
        rate = request.form.get('rate','').strip()
        payment = request.form.get('payment','50% upfront, 50% on delivery').strip()
        start = request.form.get('start','').strip()
        end = request.form.get('end','').strip()
        your_name = request.form.get('your_name','').strip()
        client_sig = request.form.get('client_sig', client).strip()

        # Make a simple PDF
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
        c = canvas.Canvas(tmp.name, pagesize=LETTER)
        width, height = LETTER
        x, y = inch, height - inch
        def write(line, dy=14, bold=False):
            nonlocal y
            c.setFont("Helvetica-Bold" if bold else "Helvetica", 11)
            c.drawString(x, y, line); y -= dy

        write("FREELANCE SERVICES AGREEMENT", bold=True); y -= 6
        write(f"Provider: {your_name} ({current_user.email})")
        write(f"Client: {client}")
        write(f"Project: {project}")
        write(f"Industry: {current_user.industry}")
        write(f"Start: {start}    End: {end}")
        y -= 10
        write("1. Scope of Work", bold=True)
        for line in scope.split("\\n"):
            write(f"   - {line}")
        y -= 6
        write("2. Compensation", bold=True)
        write(f"   - Rate/Price: {rate}")
        write(f"   - Payment Terms: {payment}")
        y -= 6
        write("3. Ownership & Deliverables", bold=True)
        write("   - Final deliverables are transferred upon full payment.")
        write("   - Portfolio use permitted unless the client requests NDA.")
        y -= 6
        write("4. Timeline & Revisions", bold=True)
        write("   - Reasonable revisions included; additional work billed at the standard rate.")
        y -= 6
        write("5. Independent Contractor", bold=True)
        write("   - The provider acts as an independent contractor, not an employee.")
        y -= 6
        write("6. Signatures", bold=True); y -= 4
        write(f"Provider: {your_name}   (signature) ____________________", dy=18)
        write(f"Client: {client_sig}    (signature) ____________________", dy=18)
        c.showPage(); c.save()
        tmp.flush()
        return send_file(tmp.name, as_attachment=True, download_name="WorkSuite_Contract.pdf")
    return render_template('contracts.html', user=current_user)

@app.route('/export/csv/<kind>')
@login_required
def export_csv(kind):
    if gate(): return redirect(url_for('subscribe'))
    si = io.StringIO(); cw = csv.writer(si)
    if kind=='income':
        cw.writerow(['date','client','amount'])
        for i in Income.query.filter_by(user_id=current_user.id).all():
            cw.writerow([i.dt.isoformat(), i.client, i.amount])
    else:
        cw.writerow(['date','category','amount'])
        for e in Expense.query.filter_by(user_id=current_user.id).all():
            cw.writerow([e.dt.isoformat(), e.category, e.amount])
    return Response(si.getvalue().encode('utf-8'), mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename={kind}.csv'})

@app.route('/settings', methods=['GET','POST'])
@login_required
def settings():
    if gate(): return redirect(url_for('subscribe'))
    if request.method=='POST':
        current_user.currency = request.form.get('currency','USD')
        current_user.income_goal = float(request.form.get('income_goal', current_user.income_goal))
        current_user.expense_goal = float(request.form.get('expense_goal', current_user.expense_goal))
        current_user.tax_rate = float(request.form.get('tax_rate', current_user.tax_rate))
        current_user.billable_hours = int(request.form.get('billable_hours', current_user.billable_hours))
        current_user.industry = request.form.get('industry', current_user.industry)
        db.session.commit(); flash('Settings updated.','success'); return redirect(url_for('dashboard'))
    industries = ['General','Design','Development','Marketing','Consulting','Photo/Video','Writing','Other']
    return render_template('settings.html', user=current_user, industries=industries)

if __name__ == '__main__':
    with app.app_context(): db.create_all()
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))
