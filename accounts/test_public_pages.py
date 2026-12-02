"""Public pages: landing page, policy/help pages, live search, no dead links."""
from django.test import TestCase, Client
from django.urls import reverse
from django.contrib.auth import get_user_model
from accounts.models import HandymanProfile
from services.models import ServiceArea, ServiceCategory, Service
import re

class Smoke(TestCase):
    def test_pages(self):
        c = Client()
        for n in ['home','terms','privacy','help_center','about','contact','trust_safety','accessibility','professional_resources']:
            r = c.get(reverse('accounts:'+n))
            self.assertEqual(r.status_code, 200, n)
            html = r.content.decode()
            self.assertNotIn('href="#"', html, n)
            for h in re.findall(r'href="(/[^"#]*)', html):
                if h.startswith('/static') : continue
                self.assertIn(c.get(h.split('?')[0]).status_code, (200,302,405), (n,h))
        html = c.get('/terms').content.decode()
        self.assertIn('placeholder', html.lower())
    def test_live(self):
        U = get_user_model()
        u = U.objects.create_user(username='sam', email='s@e.com', password='Str0ngPass!word', role='handyman', first_name='Sam', last_name='Lee')
        p = HandymanProfile.objects.create(user=u, status='ACTIVE')
        p.categories.add(ServiceCategory.objects.get(name='Plumbing'))
        p.service_areas.add(ServiceArea.objects.get(name='Moka'))
        c = Client()
        html = c.get('/').content.decode()
        self.assertIn('Sam Lee', html); self.assertIn('Verified local pros', html)
        j = c.get('/services/search/?region=Moka').json()['results']
        self.assertTrue(j and all(x['category']=='Plumbing' for x in j))
        self.assertEqual(c.get('/services/search/?region=Flacq').json()['results'], [])
        self.assertGreater(len(c.get('/services/search/').json()['results']), 10)
        r = c.get('/services/results/?q=plumbing&region=Moka'); self.assertIn('Sam Lee', r.content.decode())
        r = c.get('/services/results/?q=zzzz'); self.assertNotIn('Sam Lee', r.content.decode())
    def test_nonpros_home(self):
        html = Client().get('/').content.decode()
        self.assertNotIn('id="professionals"', html); self.assertIn('Free', html)
    def test_logged_in_nav(self):
        U = get_user_model(); U.objects.create_user(username='cu', email='c@e.com', password='Str0ngPass!word', role='customer')
        c = Client(); c.login(username='cu', password='Str0ngPass!word')
        html = c.get('/').content.decode(); self.assertIn('My account', html)
