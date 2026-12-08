"""Divera-Login über die feste Divera-ID, Prüfung auf aktive Mitglieder und IdP-Gruppenabgleich mit Festsetzung."""
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.test import RequestFactory, TestCase, override_settings
from django.contrib.sessions.backends.db import SessionStore
from django.urls import reverse

from app import login_function as lf
from app.login_function import DiveraError
from .models import AutoGroupRule, DiveraQualification, PinnedGroup, Profile
from .tests import grant
from .utils import sync_idp_groups


def member(ucr=111, quals=(), first='Max', last='Muster'):
    return {'ucr': ucr, 'firstname': first, 'lastname': last, 'qualifications': list(quals), 'groups': []}


class DiveraLoginTests(TestCase):
    def setUp(self):
        self.request = RequestFactory().post('/login/')
        self.request.session = SessionStore()

    def login(self, username='max@example.org', password='pw', member_data=None, error=None):
        with patch.object(lf, 'divera_authenticate', return_value='token') as auth_mock, \
                patch.object(lf, 'divera_member_data', return_value=member_data or member()):
            if error:
                auth_mock.side_effect = error
            return lf.login(username, password, self.request)

    def test_new_divera_user_is_linked_by_ucr(self):
        user = self.login('Max@Example.org')
        self.assertEqual(user.username, 'max@example.org')
        self.assertEqual(user.profile.divera_ucr, 111)
        # Anderer Login-Name, gleiche Divera-ID → dasselbe Konto
        same = self.login('max.muster', member_data=member())
        self.assertEqual(same.pk, user.pk)

    def test_existing_local_account_is_not_taken_over(self):
        local = User.objects.create_user('chef@example.org', password='geheim')
        self.assertIsNone(self.login('chef@example.org', 'divera-pw', member_data=member(ucr=222)))
        local.refresh_from_db()
        self.assertTrue(local.check_password('geheim'))
        self.assertIn('anderes Konto', self.request.session['login_error'])

    def test_divera_account_always_checked_against_divera(self):
        user = self.login()
        # Passwort lokal noch gültig, Divera lehnt aber ab (Passwort geändert / Konto entfernt)
        result = self.login(error=DiveraError('rejected', 'Ungültige Divera-Zugangsdaten.'))
        self.assertIsNone(result)
        # Divera nicht erreichbar → lokal gespeichertes Passwort als Notfall
        result = self.login(error=DiveraError('unreachable', 'Divera ist aktuell nicht erreichbar.'))
        self.assertEqual(result.pk, user.pk)

    def test_left_member_is_deactivated_and_reactivated_on_return(self):
        user = self.login()
        with patch.object(lf, 'divera_authenticate', return_value='token'), \
                patch.object(lf, 'divera_member_data', side_effect=DiveraError('not_member', 'weg')):
            self.assertIsNone(lf.login('max@example.org', 'pw', self.request))
        user.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertIsNotNone(user.profile.divera_left_at)
        # Wieder im Standort → Konto wieder aktiv
        self.assertTrue(self.login().is_active)

    def test_admin_locked_account_stays_locked(self):
        user = self.login()
        User.objects.filter(pk=user.pk).update(is_active=False)
        self.assertIsNone(self.login())


class IdpGroupSyncTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('jugend')
        self.profile = Profile.objects.create(user=self.user, login_source=Profile.SOURCE_DIVERA,
                                              divera_qualifications=[1])
        self.divera_group = Group.objects.create(name='Bronze-Prüflinge')
        AutoGroupRule.objects.create(group=self.divera_group, divera_qual_ids=[1])
        self.entra_group = Group.objects.create(name='Betreuer')
        AutoGroupRule.objects.create(group=self.entra_group, entra_group_ids=['abc'])

    def test_divera_rule_adds_and_removes(self):
        sync_idp_groups(self.user)
        self.assertTrue(self.user.groups.filter(pk=self.divera_group.pk).exists())
        Profile.objects.filter(pk=self.profile.pk).update(divera_qualifications=[])
        sync_idp_groups(self.user)
        self.assertFalse(self.user.groups.filter(pk=self.divera_group.pk).exists())

    def test_unknown_source_does_not_remove(self):
        # Nie per Entra angemeldet: Entra-Regel kann nicht entscheiden → manuelle Mitgliedschaft bleibt
        self.user.groups.add(self.entra_group)
        sync_idp_groups(self.user)
        self.assertTrue(self.user.groups.filter(pk=self.entra_group.pk).exists())

    def test_pinned_membership_survives(self):
        Profile.objects.filter(pk=self.profile.pk).update(divera_qualifications=[], entra_group_ids=[])
        PinnedGroup.objects.create(user=self.user, group=self.divera_group)
        self.user.groups.add(self.divera_group, self.entra_group)
        sync_idp_groups(self.user)
        groups = set(self.user.groups.values_list('pk', flat=True))
        self.assertIn(self.divera_group.pk, groups)
        self.assertNotIn(self.entra_group.pk, groups)

    @override_settings(AZURE_GROUPS_MAPPING={'admins-oid': 'LA-Tool-Admins'})
    def test_entra_mapping_respects_pins(self):
        admins = Group.objects.create(name='LA-Tool-Admins')
        self.user.groups.add(admins)
        Profile.objects.filter(pk=self.profile.pk).update(entra_group_ids=['other'])
        sync_idp_groups(self.user)
        self.assertFalse(self.user.groups.filter(pk=admins.pk).exists())
        PinnedGroup.objects.create(user=self.user, group=admins)
        self.user.groups.add(admins)
        sync_idp_groups(self.user)
        self.assertTrue(self.user.groups.filter(pk=admins.pk).exists())


class PinGroupAdminTests(TestCase):
    def setUp(self):
        self.target = User.objects.create_user('jugend')
        self.group = Group.objects.create(name='Betreuer')
        self.admin = User.objects.create_user('admin')
        grant(self.admin, 'access_admin', 'manage_users')

    def post(self, action):
        return self.client.post(reverse('admin_users'), {'user_id': self.target.pk, 'action': action,
                                                         'group_id': self.group.pk})

    def test_pinning_requires_manage_groups(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.post('add_group').status_code, 403)

    def test_add_pin_unpin_remove(self):
        grant(self.admin, 'manage_groups')
        self.client.force_login(self.admin)
        self.post('add_group')
        self.assertTrue(PinnedGroup.objects.filter(user=self.target, group=self.group).exists())
        self.post('unpin_group')
        self.assertFalse(PinnedGroup.objects.exists())
        self.assertTrue(self.target.groups.filter(pk=self.group.pk).exists())
        self.post('remove_group')
        self.assertFalse(self.target.groups.filter(pk=self.group.pk).exists())


class GroupPermissionAdminTests(TestCase):
    """Rechte an Gruppen vergeben (z.B. für die per Entra zugeordnete Admin-Gruppe)."""

    def setUp(self):
        self.group = Group.objects.create(name='LA-Tool-Admins')
        self.admin = User.objects.create_user('admin')
        grant(self.admin, 'access_admin', 'manage_groups', 'manage_exams')
        self.member = User.objects.create_user('betreuer')
        self.member.groups.add(self.group)

    def test_set_permissions_member_inherits(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse('admin_autogroup_edit', args=[self.group.pk]), {
            'group_name': 'LA-Tool-Admins', 'entra_group_ids_text': '', 'perms': ['access_admin', 'manage_exams', 'unbekannt'],
        })
        self.assertEqual(response.status_code, 302)
        codes = set(self.group.permissions.values_list('codename', flat=True))
        self.assertEqual(codes, {'access_admin', 'manage_exams'})
        self.assertTrue(User.objects.get(pk=self.member.pk).has_perm('app.access_admin'))
        self.assertFalse(AutoGroupRule.objects.filter(group=self.group).exists())  # keine leere Regel angelegt

        self.client.post(reverse('admin_autogroup_edit', args=[self.group.pk]), {
            'group_name': 'LA-Tool-Admins', 'entra_group_ids_text': '', 'perms': ['access_admin'],
        })
        self.assertEqual(set(self.group.permissions.values_list('codename', flat=True)), {'access_admin'})

    def test_list_shows_groups_without_rule(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('admin_autogroup_list'))
        self.assertContains(response, 'LA-Tool-Admins')

    def test_requires_manage_groups(self):
        other = User.objects.create_user('other')
        grant(other, 'access_admin', 'manage_users')
        self.client.force_login(other)
        response = self.client.post(reverse('admin_autogroup_edit', args=[self.group.pk]), {
            'group_name': 'LA-Tool-Admins', 'perms': ['access_admin', 'manage_groups'],
        })
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.group.permissions.exists())


class DiveraQualificationTests(TestCase):
    """Qualifikations-Definitionen aus Divera für die Auswahl bei Auto-Gruppen (Issue #9)."""

    # Aufbau wie in der Divera-Antwort (pull/all, data.cluster)
    CLUSTER = {'qualification': {
        '30132': {'name': 'Leistungsabzeichen Bronze', 'shortname': 'LA B'},
        '24131': {'name': 'Jugendhelfer', 'shortname': 'JHE'},
    }}

    def test_definitions_are_stored_and_updated(self):
        lf._store_divera_cluster_quals(self.CLUSTER)
        lf._store_divera_cluster_quals({'qualification': {'30132': {'name': 'LA Bronze', 'shortname': 'B'}}})
        self.assertEqual(
            list(DiveraQualification.objects.order_by('qual_id').values_list('qual_id', 'name', 'short_name')),
            [(24131, 'Jugendhelfer', 'JHE'), (30132, 'LA Bronze', 'B')])

    def test_invalid_data_is_ignored(self):
        lf._store_divera_cluster_quals({'qualification': [1, 2]})
        lf._store_divera_cluster_quals({'qualification': {'abc': {'name': 'X'}}})
        self.assertFalse(DiveraQualification.objects.exists())

    def test_sync_stores_definitions(self):
        pulls = [
            {'success': True, 'data': {'ucr': {'9': {'cluster_id': 20369}}}},
            {'success': True, 'data': {'cluster': {**self.CLUSTER, 'consumer': {'1': {'qualifications': [30132]}}}}},
        ]
        with patch('la_tool.env.DIVERA_ADMIN_USER_API_KEY', 'key'), patch('la_tool.env.DIVERA_Site_ID', '20369'),                 patch('app.management.commands.sync_divera_users._divera_pull', side_effect=pulls):
            call_command('sync_divera_users', stdout=StringIO(), stderr=StringIO())
        self.assertEqual(DiveraQualification.objects.count(), 2)

    def test_autogroup_edit_lists_qualifications(self):
        lf._store_divera_cluster_quals(self.CLUSTER)
        group = Group.objects.create(name='Bronze')
        AutoGroupRule.objects.create(group=group, divera_qual_ids=[30132, 99999])
        admin = User.objects.create_user('admin')
        grant(admin, 'access_admin', 'manage_groups')
        self.client.force_login(admin)
        response = self.client.get(reverse('admin_autogroup_edit', args=[group.pk]))
        self.assertContains(response, 'Leistungsabzeichen Bronze')
        self.assertContains(response, 'Jugendhelfer')
        # Gewählte, aber unbekannte Qualifikation bleibt sichtbar und damit beim Speichern erhalten
        self.assertContains(response, 'id="qual_99999"')
        self.assertEqual(response.context['selected_divera_qual_ids'], {30132, 99999})


class SyncDiveraUsersTests(TestCase):
    def setUp(self):
        self.stay = User.objects.create_user('bleibt')
        Profile.objects.create(user=self.stay, login_source=Profile.SOURCE_DIVERA, divera_ucr=1)
        # „weg“ stand früher in der Personenliste, „verwaltung“ nie (Mitglied ohne Alarmierung)
        self.gone = User.objects.create_user('weg')
        Profile.objects.create(user=self.gone, login_source=Profile.SOURCE_DIVERA, divera_ucr=2, divera_listed=True)
        self.admin_only = User.objects.create_user('verwaltung')
        Profile.objects.create(user=self.admin_only, login_source=Profile.SOURCE_DIVERA, divera_ucr=3)
        self.entra = User.objects.create_user('entra@thw-jugend-ge.de')
        Profile.objects.create(user=self.entra, login_source=Profile.SOURCE_ENTRA, divera_ucr=4, divera_listed=True)

    def run_sync(self, consumers):
        pulls = [
            {'success': True, 'data': {'ucr': {'9': {'cluster_id': 20369}}}},
            {'success': True, 'data': {'cluster': {'consumer': consumers}}},
        ]
        with override_settings(), patch('la_tool.env.DIVERA_ADMIN_USER_API_KEY', 'key'), \
                patch('la_tool.env.DIVERA_Site_ID', '20369'), \
                patch('app.management.commands.sync_divera_users._divera_pull', side_effect=pulls):
            call_command('sync_divera_users', stdout=StringIO(), stderr=StringIO())

    def test_missing_members_are_deactivated(self):
        self.run_sync({'1': {'qualifications': [5]}, '9': {}})
        for u in (self.stay, self.gone, self.admin_only, self.entra):
            u.refresh_from_db()
        self.assertTrue(self.stay.is_active)
        self.assertEqual(self.stay.profile.divera_qualifications, [5])
        self.assertTrue(self.stay.profile.divera_listed)
        self.assertFalse(self.gone.is_active)          # stand in der Liste, fehlt jetzt: ausgetreten
        self.assertTrue(self.admin_only.is_active)     # nie gelistet: unverändert
        self.assertTrue(self.entra.is_active)          # Entra-Konten sperrt der Divera-Abgleich nicht

    def test_entra_accounts_get_qualifications(self):
        self.run_sync({'1': {}, '4': {'qualifications': [30132]}})
        self.entra.refresh_from_db()
        self.assertEqual(self.entra.profile.divera_qualifications, [30132])

    def test_empty_member_list_changes_nothing(self):
        self.run_sync({})
        self.gone.refresh_from_db()
        self.assertTrue(self.gone.is_active)


class AdminListFilterTests(TestCase):
    """Filter der Admin-Listen Kataloge und Gruppenaufgaben."""

    def setUp(self):
        from app.models import Levels, Questions_Catalogs, Questions_GroupExercise, Questions_Theory
        self.admin = User.objects.create_user('admin')
        grant(self.admin, 'access_admin', 'manage_group_exercises')
        self.client.force_login(self.admin)
        self.a = Levels.objects.create(name='Stufe A', slug='stufe-a', order=90)
        self.b = Levels.objects.create(name='Stufe B', slug='stufe-b', order=91)
        filled = Questions_Catalogs.objects.create(title='Leinen', short_title='L1', level=self.a)
        Questions_Theory.objects.create(question='?', catalog=filled, answer_text='x', answer_choice=['x'])
        Questions_Catalogs.objects.create(title='Leitern', short_title='L2', level=self.b, is_draft=True)
        Questions_Catalogs.objects.create(title='Ohne', short_title='O')
        Questions_GroupExercise.objects.create(number='G1', question='Brücke', level=self.a)
        Questions_GroupExercise.objects.create(number='G2', question='Steg', file='Aufgaben-Gruppe/x.pdf')

    def catalogs(self, **params):
        response = self.client.get(reverse('admin_catalog'), params)
        return {c.title for c in response.context['catalogs']} & {'Leinen', 'Leitern', 'Ohne'}

    def groups(self, **params):
        response = self.client.get(reverse('admin_group_list'), params)
        return {q.number for _, items in response.context['sections'] for q in items}

    def test_catalog_filters(self):
        self.assertEqual(self.catalogs(stufe='stufe-a'), {'Leinen'})
        self.assertEqual(self.catalogs(stufe='ohne'), {'Ohne'})
        self.assertEqual(self.catalogs(status='draft'), {'Leitern'})
        self.assertEqual(self.catalogs(q='l2'), {'Leitern'})
        self.assertEqual(self.catalogs(inhalt='leer'), {'Leitern', 'Ohne'})

    def test_group_filters(self):
        self.assertEqual(self.groups(stufe='stufe-a'), {'G1'})
        self.assertEqual(self.groups(stufe='alle'), {'G2'})
        self.assertEqual(self.groups(datei='mit'), {'G2'})
        self.assertEqual(self.groups(q='brü'), {'G1'})
