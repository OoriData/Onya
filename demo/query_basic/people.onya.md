<!-- -*- mode: markdown -*- -->
<!-- Onya Literate: a few dozen people, their employers and cities, for the query_basic demo. -->

# @docheader

* @document: http://example.org/people-graph
* @nodebase: http://example.org/people/
* @schema: https://schema.org/
* @interpretations:
    * age: integer
    * startDate: integer

# Chuks [Person]

* name: Chukwuemeka Okafor
* age: 28
* jobTitle: Data Engineer
* worksFor -> Zuma
* homeLocation -> Lagos
* knows -> Ify
  * startDate: 2018
* knows -> Tunde
  * startDate: 2021
* knows -> Ngozi
  * startDate: 2009
* knows -> Adaeze
  * startDate: 2023

# Ify [Person]

* name: Ifeoma Obasi
* age: 31
* jobTitle: Product Manager
* worksFor -> Zuma
* homeLocation -> Lagos
* knows -> Obinna
  * startDate: 2021

# Ngozi [Person]

* name: Ngozi Okonkwo
* age: 45
* jobTitle: Cardiologist
* worksFor -> Unity
* homeLocation -> Enugu
* knows -> Funmi
  * startDate: 2018

# Emeka [Person]

* name: Emeka Nwosu
* age: 52
* jobTitle: Civil Engineer
* worksFor -> Ridgeline
* homeLocation -> Abuja
* knows -> Kwame
  * startDate: 2022
* knows -> Musa
  * startDate: 2018

# Adaeze [Person]

* name: Adaeze Eze
* age: 24
* jobTitle: Junior Developer
* worksFor -> Zuma
* homeLocation -> Lagos
* knows -> Sade
  * startDate: 2012

# Tunde [Person]

* name: Babatunde Adeyemi
* age: 38
* jobTitle: Data Scientist
* worksFor -> Zuma
* homeLocation -> Lagos
* knows -> Chuks
  * startDate: 2022
* knows -> Emeka
  * startDate: 2009
* knows -> Njeri
  * startDate: 2012
* knows -> Sade
  * startDate: 2006

# Funmi [Person]

* name: Olufunmilayo Bakare
* age: 61
* jobTitle: Professor of History
* worksFor -> Nsukka
* homeLocation -> Enugu
* knows -> Kelechi
  * startDate: 2014
* knows -> Nnamdi
  * startDate: 2023

# Kelechi [Person]

* name: Kelechi Iwu
* age: 33
* jobTitle: Nurse
* worksFor -> Unity
* homeLocation -> Enugu
* knows -> Adaeze
  * startDate: 2006
* knows -> Efua
  * startDate: 2022
* knows -> Funmi
  * startDate: 2007
* knows -> Zainab
  * startDate: 2023

# Bisi [Person]

* name: Abisola Oyelaran
* age: 29
* jobTitle: UX Designer
* worksFor -> Asoke
* homeLocation -> Accra
* knows -> Abena
  * startDate: 2019
* knows -> Dayo
  * startDate: 2019
* knows -> Efua
  * startDate: 2015
* knows -> Yemi
  * startDate: 2023

# Kwame [Person]

* name: Kwame Mensah
* age: 41
* jobTitle: Architect
* worksFor -> Ridgeline
* homeLocation -> Accra
* knows -> Efua
  * startDate: 2012
* knows -> Kofi
  * startDate: 2007

# Ama [Person]

* name: Ama Owusu
* age: 36
* jobTitle: Software Engineer
* worksFor -> Asoke
* homeLocation -> Accra
* knows -> Abena
  * startDate: 2014
* knows -> Amina
  * startDate: 2007
* knows -> Efua
  * startDate: 2024
* knows -> Obinna
  * startDate: 2019

# Kofi [Person]

* name: Kofi Boateng
* age: 27
* jobTitle: Data Analyst
* worksFor -> Asoke
* homeLocation -> Accra
* knows -> Yaw
  * startDate: 2015

# Efua [Person]

* name: Efua Asante
* age: 55
* jobTitle: Hospital Administrator
* worksFor -> Unity
* homeLocation -> Accra
* knows -> Ify
  * startDate: 2022
* knows -> Kemi
  * startDate: 2007

# Wanjiru [Person]

* name: Wanjiru Kamau
* age: 34
* jobTitle: Machine Learning Engineer
* worksFor -> Zuma
* homeLocation -> Nairobi
* knows -> Achieng
  * startDate: 2019
* knows -> Dayo
  * startDate: 2007
* knows -> Ike
  * startDate: 2013
* knows -> Kip
  * startDate: 2007

# Otieno [Person]

* name: Otieno Odhiambo
* age: 47
* jobTitle: Professor of Physics
* worksFor -> Nsukka
* homeLocation -> Nairobi
* knows -> Funmi
  * startDate: 2019
* knows -> Nkem
  * startDate: 2014
* knows -> Wanjiru
  * startDate: 2023

# Achieng [Person]

* name: Achieng Atieno
* age: 26
* jobTitle: Software Engineer
* worksFor -> Zuma
* homeLocation -> Nairobi
* knows -> Chuks
  * startDate: 2008
* knows -> Hauwa
  * startDate: 2020
* knows -> Otieno
  * startDate: 2024
* knows -> Sade
  * startDate: 2010

# Musa [Person]

* name: Musa Abdullahi
* age: 58
* jobTitle: Civil Engineer
* worksFor -> Ridgeline
* homeLocation -> Abuja
* knows -> Kwame
  * startDate: 2012
* knows -> Tunde
  * startDate: 2017

# Zainab [Person]

* name: Zainab Bello
* age: 30
* jobTitle: Pharmacist
* worksFor -> Unity
* homeLocation -> Abuja
* knows -> Emeka
  * startDate: 2017
* knows -> Ike
  * startDate: 2019

# Hauwa [Person]

* name: Hauwa Ibrahim
* age: 43
* jobTitle: Lawyer
* worksFor -> Ridgeline
* homeLocation -> Abuja
* knows -> Kwame
  * startDate: 2016
* knows -> Musa
  * startDate: 2018
* knows -> Yaw
  * startDate: 2012
* knows -> Zainab
  * startDate: 2017

# Obinna [Person]

* name: Obinna Chukwu
* age: 39
* jobTitle: Product Manager
* worksFor -> Asoke
* homeLocation -> Lagos
* knows -> Ify
  * startDate: 2009

# Chiamaka [Person]

* name: Chiamaka Nnadi
* age: 22
* jobTitle: Research Assistant
* worksFor -> Nsukka
* homeLocation -> Enugu
* knows -> Otieno
  * startDate: 2020

# Uzo [Person]

* name: Uzoamaka Okeke
* age: 48
* jobTitle: Professor of Chemistry
* worksFor -> Nsukka
* homeLocation -> Enugu
* knows -> Ebele
  * startDate: 2018
* knows -> Kelechi
  * startDate: 2009
* knows -> Nnamdi
  * startDate: 2022

# Segun [Person]

* name: Olusegun Afolabi
* age: 64
* jobTitle: Retired Engineer
* homeLocation -> Lagos
* knows -> Adaeze
  * startDate: 2022
* knows -> Yemi
  * startDate: 2019

# Yemi [Person]

* name: Oluwayemisi Ojo
* age: 35
* jobTitle: Data Engineer
* worksFor -> Asoke
* homeLocation -> Lagos
* knows -> Dayo
  * startDate: 2017
* knows -> Kelechi
  * startDate: 2006
* knows -> Kofi
  * startDate: 2020

# Kemi [Person]

* name: Oluwakemi Alade
* age: 27
* jobTitle: Nurse
* worksFor -> Unity
* homeLocation -> Lagos
* knows -> Ify
  * startDate: 2019

# Ike [Person]

* name: Ikechukwu Obi
* age: 50
* jobTitle: Surgeon
* worksFor -> Unity
* homeLocation -> Enugu
* knows -> Funmi
  * startDate: 2006
* knows -> Yaw
  * startDate: 2008

# Nkem [Person]

* name: Nkemdirim Ude
* age: 32
* jobTitle: Architect
* worksFor -> Ridgeline
* homeLocation -> Abuja
* knows -> Hauwa
  * startDate: 2022

# Sade [Person]

* name: Folasade Ige
* age: 44
* jobTitle: Software Engineer
* worksFor -> Zuma
* homeLocation -> Lagos
* knows -> Achieng
  * startDate: 2007

# Yaw [Person]

* name: Yaw Darko
* age: 37
* jobTitle: Machine Learning Engineer
* worksFor -> Asoke
* homeLocation -> Accra
* knows -> Yemi
  * startDate: 2013

# Abena [Person]

* name: Abena Ofori
* age: 23
* jobTitle: UX Designer
* worksFor -> Asoke
* homeLocation -> Accra
* knows -> Kofi
  * startDate: 2020
* knows -> Obinna
  * startDate: 2008

# Njeri [Person]

* name: Njeri Wambui
* age: 40
* jobTitle: Data Scientist
* worksFor -> Zuma
* homeLocation -> Nairobi
* knows -> Dayo
  * startDate: 2008
* knows -> Funmi
  * startDate: 2015
* knows -> Sade
  * startDate: 2009

# Kip [Person]

* name: Kipchoge Rotich
* age: 29
* jobTitle: Civil Engineer
* worksFor -> Ridgeline
* homeLocation -> Nairobi
* knows -> Achieng
  * startDate: 2011
* knows -> Nkem
  * startDate: 2021
* knows -> Wanjiru
  * startDate: 2016

# Amina [Person]

* name: Amina Yusuf
* age: 53
* jobTitle: Lawyer
* worksFor -> Ridgeline
* homeLocation -> Abuja
* knows -> Nkem
  * startDate: 2021

# Dayo [Person]

* name: Adedayo Ogunleye
* age: 31
* jobTitle: Software Engineer
* worksFor -> Zuma
* homeLocation -> Lagos
* knows -> Ify
  * startDate: 2010
* knows -> Nkem
  * startDate: 2016
* knows -> Sade
  * startDate: 2016

# Nnamdi [Person]

* name: Nnamdi Azikiwe Okoro
* age: 67
* jobTitle: Professor of Political Science
* worksFor -> Nsukka
* homeLocation -> Enugu
* knows -> Uzo
  * startDate: 2024

# Ebele [Person]

* name: Ebele Mbah
* age: 26
* jobTitle: Pharmacist
* worksFor -> Unity
* homeLocation -> Enugu
* knows -> Amina
  * startDate: 2011
* knows -> Efua
  * startDate: 2012

# Zuma [Organization]

* name: Zuma Analytics
* location -> Lagos

# Asoke [Organization]

* name: Asoke Labs
* location -> Accra

# Unity [Organization]

* name: Unity Health
* location -> Enugu

# Ridgeline [Organization]

* name: Ridgeline Engineering
* location -> Abuja

# Nsukka [Organization]

* name: University of Nsukka
* location -> Enugu

# Lagos [City]

* name: Lagos
* addressCountry: Nigeria

# Abuja [City]

* name: Abuja
* addressCountry: Nigeria

# Enugu [City]

* name: Enugu
* addressCountry: Nigeria

# Accra [City]

* name: Accra
* addressCountry: Ghana

# Nairobi [City]

* name: Nairobi
* addressCountry: Kenya
