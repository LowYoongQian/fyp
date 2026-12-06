// Real forms against the migrated synthetic database. API calls only set up auth and verify results.
process.env.PLAYWRIGHT_BROWSERS_PATH='C:/Users/sungs/OneDrive/Desktop/Global_Env/cache/playwright';
const {chromium,expect}=require('C:/Users/sungs/OneDrive/Desktop/Global_Env/tools/fyp-testing/node_modules/@playwright/test');
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const api='http://127.0.0.1:58004',web='http://127.0.0.1:5199';
const suffix=String(Date.now()).slice(-6),code='ST9'+suffix,staffCode='T'+suffix;
const artifact=path.join(__dirname,'artifacts','academic-ui-'+Date.now());fs.mkdirSync(artifact,{recursive:true});
(async()=>{
 const browser=await chromium.launch();const context=await browser.newContext({viewport:{width:1440,height:1000}});
 const errors=[],proof={studentCode:code,staffCode,courseCode:'QA'+suffix,programmeCode:'P'+suffix,layer:'Real Browser UI + FastAPI lifespan + Alembic-created PostgreSQL'};
 await context.tracing.start({screenshots:true,snapshots:true});
 const login=await context.request.post(api+'/auth/login',{data:{identifier:'qa-e2e-admin@staff.school.edu',password:'Synthetic-E2E!123'}});assert.equal(login.status(),200);
 const session=await login.json();const headers={Authorization:'Bearer '+session.access_token};
 await context.addInitScript(s=>{sessionStorage.setItem('auth_token',s.access_token);sessionStorage.setItem('auth_user',JSON.stringify(s));sessionStorage.setItem('auth_session_expires_at',String(Date.now()+3600000));},session);
 const page=await context.newPage();page.setDefaultTimeout(15000);page.on('pageerror',e=>errors.push(e.message));
 async function mutate(method,route,action){const pending=page.waitForResponse(r=>r.url()===api+route&&r.request().method()===method);await action();const response=await pending;assert.ok([200,201].includes(response.status()),await response.text());return response.json();}
 try {
  await page.goto(web+'/admin/students');await page.getByRole('button',{name:'Add Student',exact:true}).click();
  await page.getByPlaceholder('e.g. Jane Doe').fill('UI Synthetic Student');
  await page.getByPlaceholder('e.g. ST2510091').fill(code);
  await page.locator('form input[type=email]').fill('ui-'+suffix+'@student.school.edu');
  await page.locator('form input[type=password]').fill('Synthetic!123');
  await mutate('POST','/admin/students',()=>page.getByRole('button',{name:'Create Profile',exact:true}).click());
  await page.getByPlaceholder('Search by name, student code, or email...').fill(code);
  let row=page.getByRole('row').filter({hasText:code});await expect(row).toContainText('UI Synthetic Student');
  await row.getByTitle('Edit profile').click();await page.getByPlaceholder('e.g. Jane Doe').fill('UI Updated Student');
  const students=await (await context.request.get(api+'/admin/students?search='+code,{headers})).json();proof.studentId=students.items[0].id;
  await mutate('PUT','/admin/students/'+proof.studentId,()=>page.getByRole('button',{name:'Save Changes',exact:true}).click());
  await page.reload();await page.getByPlaceholder('Search by name, student code, or email...').fill(code);
  await expect(page.getByRole('row').filter({hasText:code})).toContainText('UI Updated Student');
  proof.studentCreateEditReload='PASS';
  await page.goto(web+'/admin/staff');await page.getByRole('button',{name:'Add Staff',exact:true}).click();
  await page.getByPlaceholder('e.g. Dr. Arthur Pendragon').fill('UI Synthetic Teacher');
  await page.getByPlaceholder('e.g. T000092').fill(staffCode);
  await page.locator('form input[type=email]').fill('ui-'+suffix+'@staff.school.edu');
  await page.locator('form input[type=password]').fill('Synthetic!123');
  await mutate('POST','/admin/staff',()=>page.getByRole('button',{name:'Register Staff',exact:true}).click());
  await page.getByPlaceholder('Search by name, staff ID, or email...').fill(staffCode);
  await expect(page.getByRole('row').filter({hasText:staffCode})).toContainText('UI Synthetic Teacher');
  const staff=await (await context.request.get(api+'/admin/staff?search='+staffCode,{headers})).json();proof.staffId=staff.items[0].id;
  proof.staffCreate='PASS';
  await page.goto(web+'/admin/academics');await page.getByRole('button',{name:'Programmes',exact:true}).click();
  await page.locator('#programme-code').fill(proof.programmeCode);await page.locator('#programme-name').fill('UI Synthetic Programme');
  const programme=await mutate('POST','/admin/programmes',()=>page.getByRole('button',{name:'Add programme',exact:true}).click());proof.programmeId=programme.id;
  await page.getByRole('button',{name:'Courses',exact:true}).click();
  await page.locator('#course-code').fill(proof.courseCode);await page.locator('#course-name').fill('UI Synthetic Course');
  await page.locator('#course-programme').click();await page.getByPlaceholder('Search programme code or name').fill(proof.programmeCode);
  await page.getByRole('button',{name:proof.programmeCode+', UI Synthetic Programme',exact:true}).click();
  const course=await mutate('POST','/admin/courses',()=>page.getByRole('button',{name:'Add course',exact:true}).click());proof.courseId=course.id;
  assert.equal(course.programme_id,proof.programmeId);proof.programmeCourseCreate='PASS';
  // Academic Model V2 (§8): a programme can be edited; a course is a draft until a semester's Setup gives it classes and teachers.
  await page.getByRole('button',{name:'Programmes',exact:true}).click();
  await page.getByRole('button',{name:'Edit programme '+proof.programmeCode,exact:true}).click();
  await page.locator('#edit-programme-name').fill('UI Edited Programme');
  const edited=await mutate('PUT','/admin/programmes/'+proof.programmeId,()=>page.getByRole('button',{name:'Save changes',exact:true}).click());
  assert.equal(edited.name,'UI Edited Programme');proof.programmeEdit='PASS';
  await page.getByRole('button',{name:'Semesters',exact:true}).click();
  await page.getByRole('button',{name:/^Semester programme:/}).click();
  await page.getByRole('option',{name:proof.programmeCode+' · UI Edited Programme',exact:true}).click();
  await page.getByRole('textbox',{name:'Semester name',exact:true}).fill('UI Term '+suffix);
  // The start date defaults to tomorrow (Malaysia time), the earliest allowed; the end date follows from the type.
  const tomorrow=new Date(Date.now()+8*3600e3+86400e3).toISOString().slice(0,10);
  await page.getByRole('checkbox',{name:new RegExp(proof.courseCode)}).click();
  const semester=await mutate('POST','/admin/semesters',()=>page.getByRole('button',{name:'Save semester',exact:true}).click());
  proof.semesterId=semester.id;assert.deepEqual(semester.course_ids,[proof.courseId]);assert.equal(semester.start_date,tomorrow);proof.semesterCreate='PASS';
  // Setup: one group, the student placed in it (which enrols them), and a teacher per offered class.
  await page.getByRole('button',{name:'Setup of UI Term '+suffix,exact:true}).click();
  const setup=page.getByRole('dialog').filter({hasText:'Setup · UI Term '+suffix});
  await expect(setup.locator('[data-setup-badge]')).toHaveAttribute('data-setup-badge','incomplete');
  await setup.getByRole('button',{name:'Groups',exact:true}).click();
  await mutate('POST','/admin/semesters/'+proof.semesterId+'/class-groups',()=>setup.getByRole('button',{name:'Add group',exact:true}).click());
  await setup.getByRole('searchbox',{name:'Search students without a group'}).fill(code);
  await setup.getByRole('button',{name:'Add UI Updated Student to a group',exact:true}).click();
  await page.getByRole('radio',{name:/^G1 /}).check();
  await mutate('PUT','/admin/semesters/'+proof.semesterId+'/groups/'+proof.studentId,()=>page.getByRole('button',{name:'Continue',exact:true}).click());
  await expect(setup.getByRole('region',{name:'Group G1'})).toContainText(code);proof.groupPlacement='PASS';
  await setup.getByRole('button',{name:'Teaching',exact:true}).click();
  for(const [cell,label] of [['Lecture-All','Lecture All'],['Tutor-G1','Tutorial G1']]){
   const box=setup.locator('[data-teaching-course="'+proof.courseCode+'"] [data-teaching-cell="'+cell+'"]');
   await box.getByRole('button',{name:proof.courseCode+' '+label+': not offered',exact:true}).click();
   const menu=page.getByRole('dialog',{name:'Choose the teacher for '+proof.courseCode+' '+label,exact:true});
   await menu.getByRole('searchbox',{name:'Search staff'}).fill(staffCode);
   const saved=await mutate('PUT','/admin/semesters/'+proof.semesterId+'/teaching',()=>menu.getByRole('button',{name:new RegExp(staffCode)}).click());
   assert.equal(saved.changed,true);assert.ok(saved.class&&saved.class.day&&saved.class.room,JSON.stringify(saved));
   await expect(box.locator('[data-slot]')).toContainText(saved.class.room);
  }
  await expect(setup.locator('[data-setup-badge]')).toHaveAttribute('data-setup-badge','ready');proof.teachingAndReadiness='PASS';
  await setup.getByRole('button',{name:'Close',exact:true}).click();
  const timetable=await (await context.request.get(api+'/admin/timetable?semester_id='+proof.semesterId+'&programme_id='+proof.programmeId,{headers})).json();
  assert.equal(timetable.length,2);assert.ok(timetable.every(row=>row.editable===true),'an upcoming semester stays editable');proof.upcomingTimetableEditable='PASS';
  // The staff-role and enrolment lists are read-only: their write forms are gone, and they show what Setup created.
  await page.getByRole('button',{name:'Staff Roles',exact:true}).click();
  await expect(page.getByRole('button',{name:'Assign staff'})).toHaveCount(0);
  await page.getByPlaceholder('Search staff, course or role').fill(staffCode);
  await expect(page.locator('section[aria-labelledby="staff-records-title"]')).toContainText(proof.courseCode);
  await page.getByRole('button',{name:'Student Allocation',exact:true}).click();
  await expect(page.getByRole('button',{name:'Save Student Allocation'})).toHaveCount(0);
  await page.getByPlaceholder('Search student, ID, programme or course').fill(code);
  await expect(page.locator('section[aria-labelledby="students-records-title"]')).toContainText(proof.courseCode);
  const enrolled=await (await context.request.get(api+'/admin/enrolments',{headers})).json();
  assert.deepEqual(enrolled.filter(e=>e.student_id===proof.studentId).map(e=>[e.course_id,e.class_group]),[[proof.courseId,'G1']],'placing the student in G1 enrols them in the course');proof.readOnlyLists='PASS';
  // Timetable (§8.5): reach the upcoming semester through the real navigation, edit one class, and prove the edit persisted.
  await page.getByRole('button',{name:'Timetable',exact:true}).first().click();
  await expect(page).toHaveURL(/admin.timetable/);
  await page.getByRole('button',{name:/^Programme:/}).click();
  await page.getByRole('option',{name:proof.programmeCode+' · UI Edited Programme',exact:true}).click();
  await page.getByRole('button',{name:'View timetable for UI Term '+suffix,exact:true}).click();
  await expect(page).toHaveURL(new RegExp('semester='+proof.semesterId));
  await expect(page.getByText('This timetable cannot be opened')).toHaveCount(0);
  await expect(page.getByText('weeks · Upcoming')).toBeVisible();
  const lectureRow=page.getByRole('row').filter({hasText:proof.courseCode}).filter({hasText:'All groups'});
  await expect(lectureRow).toHaveCount(1);
  // A free target: another weekday than both classes, 08:00–10:00, and a room no other class uses (no group/teacher/room clash).
  const lecture=timetable.find(row=>row.role==='Lecture'),tutorial=timetable.find(row=>row.role==='Tutor');
  const day=['Monday','Tuesday','Wednesday','Thursday','Friday'].find(d=>d!==lecture.schedule_day&&d!==tutorial.schedule_day);
  const room='UI Room '+suffix;
  await lectureRow.getByRole('button',{name:'Edit',exact:true}).click();
  const dialog=page.getByRole('dialog').filter({hasText:'Edit class time'});
  await dialog.getByRole('button',{name:lecture.schedule_day,exact:true}).click();
  await page.getByRole('listbox').getByRole('option',{name:day,exact:true}).click();   // the day list floats outside the dialog
  await dialog.locator('input[type=time]').nth(0).fill('08:00');
  await dialog.locator('input[type=time]').nth(1).fill('10:00');
  await dialog.locator('input[type=text]').fill(room);
  await mutate('PUT','/admin/timetable/'+lecture.meeting_id,()=>dialog.getByRole('button',{name:'Save',exact:true}).click());
  await expect(lectureRow).toContainText(day.slice(0,3)+' 08:00-10:00');await expect(lectureRow).toContainText(room);
  // Persistence: a full reload of the same address shows the saved slot, and the server returns it.
  await page.reload();
  await expect(page.getByRole('row').filter({hasText:proof.courseCode}).filter({hasText:'All groups'})).toContainText(day.slice(0,3)+' 08:00-10:00');
  await expect(page.getByRole('row').filter({hasText:proof.courseCode}).filter({hasText:'All groups'})).toContainText(room);
  const saved=(await (await context.request.get(api+'/admin/timetable?semester_id='+proof.semesterId+'&programme_id='+proof.programmeId,{headers})).json()).find(row=>row.meeting_id===lecture.meeting_id);
  assert.deepEqual([saved.schedule_day,saved.schedule_start,saved.schedule_end,saved.schedule_room],[day,'08:00','10:00',room]);proof.timetableEditPersisted='PASS';
  await page.screenshot({path:path.join(artifact,'academic-success.png'),fullPage:true});
  await page.goto(web+'/admin/students');await page.getByPlaceholder('Search by name, student code, or email...').fill(code);
  row=page.getByRole('row').filter({hasText:code});await row.getByTitle('Delete student').click();
  await mutate('DELETE','/admin/students/'+proof.studentId,()=>page.getByRole('button',{name:'Yes, delete it',exact:true}).click());
  await expect(row).toHaveCount(0);assert.equal((await (await context.request.get(api+'/admin/students?search='+code,{headers})).json()).total,0);
  proof.studentDelete='PASS';assert.deepEqual(errors,[]);proof.status='PASS';
  console.log('PASS',JSON.stringify(proof));
 } catch(error) {proof.status='FAIL';proof.error=error.message;console.error(error);console.error((await page.locator('body').innerText()).slice(-2600));await page.screenshot({path:path.join(artifact,'failure.png'),fullPage:true});process.exitCode=1;}
 finally {fs.writeFileSync(path.join(artifact,'result.json'),JSON.stringify(proof,null,2));await context.tracing.stop({path:path.join(artifact,'trace.zip')});await browser.close();console.log('Evidence:',artifact);}
})().catch(e=>{console.error(e);process.exitCode=1;});
