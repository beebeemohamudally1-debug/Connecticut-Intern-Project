# HandyConnect: GitHub Rules for Everyone

Work keeps getting lost when branches are merged. Follow these rules every time.

1. **Never push to main.** Always work on your own branch.
2. **Always open a pull request.** Your work goes into main only through a PR.
3. **Always wait for the review.** Don't merge your own PR. The Integration and Testing team reviews it and merges it.
4. **Push little by little.** Commit and push each small piece as soon as it works. Don't keep a week of work on your computer and push it all at once.
5. **Get the latest main first.** Before you start, and again before you open your PR, bring the latest main into your branch.
6. **Only change your own lines.** Never paste a whole file from an old version, a zip or a chat over the file in the project.
7. **Conflicts: keep both sides.** Never pick one whole version of a file. Keep your lines and the other person's lines. If you are not sure, ask before you push.
8. **Check before you push.** On GitHub, open **Files changed** in your PR. Red lines are lines you are removing. If you see red lines you didn't mean to remove, stop and ask.

## How to get the latest main without losing your work

Do this before you start work each day, and again before you open your PR. Replace `your-branch` with your branch name.

1. **Put your unfinished work aside.** If you have changes you haven't committed yet, stash them:

   ```
   git stash
   ```

   (If your work is ready, commit it instead: `git add .` then `git commit -m "what you did"`.)

2. **Get the latest main:**

   ```
   git checkout main
   git pull origin main
   ```

3. **Go back to your branch and bring main into it:**

   ```
   git checkout your-branch
   git merge main
   ```

4. **Bring back your unfinished work:**

   ```
   git stash pop
   ```

5. **If Git says there is a conflict,** follow rule 7: keep both sides, and ask if you're not sure.
6. **Run the project and open your pages** to check that everything still works.
7. **Push to your branch:**

   ```
   git push origin your-branch
   ```

## How to open a pull request

1. **Get the latest main first** (the section above), then push your branch.
2. **Go to the project on GitHub.** A yellow bar usually shows your branch with a **Compare & pull request** button. Click it. If there's no bar, go to the **Pull requests** tab, click **New pull request**, and pick your branch.
3. **Check the branches at the top:** **base** must be main and **compare** must be your branch.
4. **Give it a clear title,** for example "Manage Services: add and edit services".
5. **Write the description:**
   - What you added or changed
   - Which pages to open to test it
   - Which files had conflicts, and how you fixed them (if any)
   - Anything that is not finished yet
6. **Open Files changed and check it.** Only your files and only your lines. If there are red lines you didn't mean to remove, fix that first.
7. **Click Create pull request.** Then tell the Integration and Testing team in the group chat.
8. **Wait for the review.** Don't merge it yourself.

## After the review

- **Approved:** the Integration and Testing team merges it. Nothing more to do.
- **Changes requested:** fix them on the same branch, then commit and push again. The PR updates by itself, so don't open a new one. Reply to the comment to say it's fixed.
- **GitHub shows a conflict on your PR:** fix it in your branch using "How to get the latest main" above, then push again.

## Never do these

- `git push --force`: it can wipe other people's work from the branch.
- `git reset --hard` or `git stash drop`: your uncommitted work is gone for good.
- `git push origin main`: main only changes through a reviewed PR.
