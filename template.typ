#set page(paper: "a4", margin: (x: 1.5cm, y: 1.2cm))
#set text(font: "Liberation Sans", size: 9.5pt, fill: rgb("#111827"))
#set par(justify: true, leading: 0.52em)

#let resume(name: "", email: "", phone: "", linkedin: "", github: "", location: "", summary: "", skills: (), experience: (), projects: (), education: (), achievements: ()) = [
  align(center)[
    #text(size: 16pt, weight: "bold", fill: rgb("#000000"))[#name] \
    #v(2pt)
    #text(size: 8.5pt, fill: rgb("#4b5563"))[#location | #email | #phone \
      #linkedin | #github]
  ]
  #v(4pt)
  #line(length: 100%, stroke: 0.5pt + rgb("#d1d5db"))
  #v(2pt)
  [== Professional Summary]
  #v(2pt)
  #summary
  #v(4pt)
  [== Technical Skills]
  #v(2pt)
  #skills.join(" • ")
  #v(4pt)
  [== Work Experience]
  #v(2pt)
  #for job in experience [
    #grid(columns: (1fr, auto), [*#job.title* — #job.company], [_#job.dates_])
    #v(1pt)
    #for point in job.bullets [- #point]
    #v(3pt)
  ]
  #if projects.len() > 0 [
    #v(4pt)
    [== Selected Projects]
    #v(2pt)
    #for project in projects [
      #grid(columns: (1fr, auto), [*#project.name*], [_#project.dates_])
      #text(size: 8.5pt, fill: rgb("#374151"))[#project.technologies.join(", ")]
      #for point in project.bullets [- #point]
      #v(2pt)
    ]
  ]
  #if education.len() > 0 [
    #v(4pt)
    [== Education]
    #v(2pt)
    #for item in education [
      #grid(columns: (1fr, auto), [*#item.degree* — #item.institution], [_#item.dates_])
      #item.cgpa \ 
      #item.coursework.join(", ")
    ]
  ]
  #if achievements.len() > 0 [
    #v(4pt)
    [== Achievements]
    #v(2pt)
    #for item in achievements [- #item]
  ]
]
