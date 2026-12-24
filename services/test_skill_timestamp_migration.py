"""Adding catalogue timestamps must not manufacture historical dates or lose skill links."""
from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from accounts.models import HandymanProfile
from services.models import Skill


class SkillTimestampMigrationTests(TransactionTestCase):
    before = [('services', '0004_service_price_range')]
    after = [('services', '0005_skill_updated_at')]

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.migrate(target)
        return executor.loader.project_state(target).apps

    def tearDown(self):
        self.migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
        super().tearDown()

    def test_upgrade_and_rollback_preserve_old_catalogue_and_memberships(self):
        apps = self.migrate(self.before)
        OldSkill = apps.get_model('services', 'Skill')
        Category = apps.get_model('services', 'ServiceCategory')
        category = Category.objects.create(name='Historical trade')
        skill = OldSkill.objects.create(name='Historical skill', category=category, is_active=False)
        other = OldSkill.objects.create(name='Historical uncategorised skill')
        user = get_user_model().objects.create_user('historical-handyman', role='handyman')
        profile = HandymanProfile.objects.create(user=user)
        profile.skills.add(skill.pk)

        self.migrate(self.after)
        saved = Skill.objects.get(pk=skill.pk)
        self.assertEqual((saved.name, saved.category_id, saved.is_active),
                         ('Historical skill', category.pk, False))
        self.assertIsNone(saved.updated_at)
        self.assertIsNone(Skill.objects.get(pk=other.pk).updated_at)
        self.assertTrue(profile.skills.filter(pk=skill.pk).exists())
        saved.name = 'Edited historical skill'
        saved.save()
        self.assertIsNotNone(saved.updated_at)

        apps = self.migrate(self.before)
        OldSkill = apps.get_model('services', 'Skill')
        self.assertEqual(OldSkill.objects.get(pk=skill.pk).name, 'Edited historical skill')
        self.assertTrue(OldSkill.objects.filter(pk=other.pk).exists())
        self.assertTrue(profile.skills.through.objects.filter(
            handymanprofile_id=profile.pk, skill_id=skill.pk,
        ).exists())
        # Restore the latest schema before returning to the rest of the suite.
        self.migrate(self.after)
        self.assertIsNone(Skill.objects.get(pk=skill.pk).updated_at)
